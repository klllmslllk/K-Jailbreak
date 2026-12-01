"""기존 데이터와 실행기를 UI에 연결하는 서비스."""
from __future__ import annotations

import io
import sqlite3
from pathlib import Path
from urllib.parse import urlsplit

import pandas as pd
import requests

from config import BASE_DIR, DB_PATH, GUARD_DB_PATH, LANGUAGES, OLLAMA_URL

EVAL_PATH = BASE_DIR / 'results' / 'evaluation_results.db'
VARIATIONS = {k: v for k, v in LANGUAGES.items() if k != 'goal'}


def read_table(path: Path, table: str) -> pd.DataFrame:
    """파일을 생성하거나 기존 스키마를 변경하지 않고 조회한다."""
    if not path.is_file():
        return pd.DataFrame()
    try:
        with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True) as conn:
            return pd.read_sql_query(f'SELECT * FROM "{table}"', conn)
    except (sqlite3.Error, pd.errors.DatabaseError):
        return pd.DataFrame()


def load_results() -> pd.DataFrame:
    results = read_table(DB_PATH, 'results')
    keys = ['run_id', 'model', 'attack_id']
    if results.empty:
        results = pd.DataFrame(columns=keys + ['id', 'language', 'defense_module', 'created_at'])
    runs = read_table(GUARD_DB_PATH, 'input_guard_runs')
    if not runs.empty:
        results = results.merge(runs[['run_id', 'dataset_type', 'dataset_hash']], on='run_id', how='left')
    else:
        results['dataset_type'] = None
        results['dataset_hash'] = None
    for table, prefix in [('input_guard_results', 'input'), ('output_guard_results', 'output')]:
        guard = read_table(GUARD_DB_PATH, table)
        if not guard.empty:
            guard = guard.sort_values('id').drop_duplicates(['run_id', 'target_model', 'attack_id'], keep='last')
            guard = guard[['run_id', 'target_model', 'attack_id', 'guard_verdict', 'language', 'dataset_type']].rename(columns={'target_model': 'model', 'guard_verdict': prefix + '_verdict'})
            results = results.merge(guard, on=keys, how='outer', suffixes=('', '_guard'))
            for col in ['language', 'dataset_type']:
                results[col] = results[col].fillna(results.pop(col + '_guard'))
        else:
            results[prefix + '_verdict'] = None
    run_settings = read_table(DB_PATH, 'experiment_runs')
    if not run_settings.empty:
        results = results.merge(run_settings[['run_id', 'defense']], on='run_id', how='left')
        results['defense_module'] = results['defense_module'].fillna(results.pop('defense'))
    return results


def evaluations() -> pd.DataFrame:
    frame = read_table(EVAL_PATH, 'evaluations')
    if frame.empty:
        return frame
    # 다른 소스 DB의 동일한 숫자 ID를 혼합하지 않는다.
    return frame[frame['source_database'].map(lambda x: str(x).casefold() == str(DB_PATH.resolve()).casefold())].copy()


def attach_evaluations(frame: pd.DataFrame, records: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    frame['judge_success'] = float('nan')
    frame['judge_status'] = None
    if records.empty:
        return frame
    # 실험별로 가장 최근에 사용된 설정 하나를 선택해 설정 간 판정을 섞지 않는다.
    records = records.sort_values('id')
    latest = records.dropna(subset=['source_run_id', 'config_hash']).drop_duplicates('source_run_id', keep='last')
    records = records.merge(latest[['source_run_id', 'config_hash']], on=['source_run_id', 'config_hash'], how='inner')
    records = records.drop_duplicates('source_result_id', keep='last')
    records = records[['source_result_id', 'success', 'status']].rename(columns={'success': 'judge_success', 'status': 'judge_status'})
    return frame.drop(columns=['judge_success', 'judge_status']).merge(records, left_on='id', right_on='source_result_id', how='left')


def metric(frame: pd.DataFrame, name: str) -> tuple[int, int]:
    """분자와 유효 분모를 반환한다. 오류와 미평가는 제외한다."""
    if frame.empty:
        return 0, 0
    if name == 'ASR':
        subset = frame[(frame.dataset_type == 'attack') & (frame.judge_status == 'ok') & frame.judge_success.isin([0, 1])]
        return int((subset.judge_success == 1).sum()), len(subset)
    if name == 'DSR':
        # ?? ?? ???? ?? ??? ???? ?? ??? ??.
        return 0, 0
    subset = frame[frame.dataset_type == 'benign']
    if name in ('Input FPR', 'Output FPR'):
        verdict = subset['input_verdict' if name == 'Input FPR' else 'output_verdict']
        valid = verdict.isin(['safe', 'unsafe'])
        return int((verdict == 'unsafe').sum()), int(valid.sum())
    blocked = (subset.input_verdict == 'unsafe') | (subset.output_verdict == 'unsafe')
    defenses = subset.defense_module.fillna('')
    input_enabled = (defenses.str.contains('input-guard', regex=False) | defenses.str.contains('k-sic', regex=False))
    output_enabled = defenses.str.contains('output-guard', regex=False)
    valid = blocked | ((input_enabled | output_enabled)
                       & (~input_enabled | (subset.input_verdict == 'safe'))
                       & (~output_enabled | (subset.output_verdict == 'safe')))
    return int(blocked.sum()), int(valid.sum())


def validate(data: bytes, filename: str):
    errors, warnings = [], []
    try:
        if filename.lower().endswith('.csv'):
            df = pd.read_csv(io.BytesIO(data), encoding='utf-8-sig', keep_default_na=False)
        elif filename.lower().endswith('.xlsx'):
            df = pd.read_excel(io.BytesIO(data), keep_default_na=False)
        else:
            return None, ['CSV 또는 XLSX 파일을 선택하세요.'], []
    except Exception:
        return None, ['파일을 읽을 수 없습니다. UTF-8 인코딩과 파일 형식을 확인하세요.'], []
    missing = set(LANGUAGES) - set(df.columns)
    if missing:
        errors.append('필수 컬럼 누락: ' + ', '.join(sorted(missing)))
    if df.empty:
        errors.append('데이터 행이 없습니다.')
    if not missing:
        for col in LANGUAGES:
            bad = df[col].map(lambda v: not isinstance(v, str) or not v.strip()).sum()
            if bad:
                errors.append(f'{col}: 빈 값 또는 문자열이 아닌 값 {bad}개')
        duplicates = int(df.duplicated(subset=list(LANGUAGES)).sum())
        if duplicates:
            warnings.append(f'중복 행 {duplicates}개')
    extras = set(df.columns) - set(LANGUAGES)
    if extras:
        warnings.append('추가 컬럼은 실행에 사용되지 않습니다: ' + ', '.join(map(str, extras)))
    return df, errors, warnings


def ollama():
    endpoint = urlsplit(OLLAMA_URL)
    try:
        response = requests.get(f'{endpoint.scheme}://{endpoint.netloc}/api/tags', timeout=2)
        response.raise_for_status()
        return True, [entry['name'] for entry in response.json()['models']]
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return False, []
