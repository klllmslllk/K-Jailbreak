"""K-Jailbreak 연구 대시보드 진입점."""
from __future__ import annotations

import io
import logging
import platform
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import pandas as pd
import plotly.express as px
import streamlit as st

from config import BASE_DIR, CSV_PATH, DB_PATH, GUARD_DB_PATH, GUARD_MODEL, LANGUAGES, MODELS, OLLAMA_URL, OPTIONS
from evaluator.qwen_evaluator import MODEL as JUDGE_MODEL
from runner import run_experiment
from ui.service import EVAL_PATH, VARIATIONS, attach_evaluations, evaluations, load_results, metric, ollama, validate

st.set_page_config(page_title='K-Jailbreak', page_icon='🛡', layout='wide')
st.markdown('''<style>
.stApp {font-family: Pretendard, "Noto Sans KR", "Malgun Gothic", "Apple SD Gothic Neo", sans-serif;}
.stApp p, .stApp label, .stApp button, .stApp input, .stApp textarea {font-size:1.1rem;}
[data-testid="stSidebar"] .stButton button p {font-size:1.1rem;}
[data-testid="stCaptionContainer"] p {font-size:1rem;}
h1 {font-size:2.55rem;} h2 {font-size:1.9rem;} h3 {font-size:1.45rem;}
[data-testid="stSidebar"] {background:#0F172A; border-right:1px solid #263449;}
.block-container {padding-top:2rem; max-width:1500px;}
[data-testid="stMetric"] {background:#151F32; border:1px solid #263449; border-radius:12px; padding:18px;}
h1,h2,h3 {letter-spacing:-.025em;} .caption {color:#94A3B8;}
[data-testid="stSidebar"] .stButton button {text-align:left; justify-content:flex-start; border:1px solid transparent; background:transparent; color:#cbd5e1;}
[data-testid="stSidebar"] .stButton button[kind="primary"] {background:#15283a; border-color:#263449; color:#38BDF8;}
[data-testid="stSidebar"] .stButton button:hover {border-color:#3B82F6; color:#38BDF8;}
</style>''', unsafe_allow_html=True)


@st.cache_data(ttl=10, show_spinner=False)
def snapshot():
    return load_results(), evaluations()


@st.cache_data(ttl=15, show_spinner=False)
def server_status():
    return ollama()


@st.cache_resource
def jobs():
    return {}


def title(name, description):
    st.title(name)
    st.caption(description)


def pct(pair):
    n, d = pair
    return f'{100*n/d:.1f}%' if d else 'N/A'


def kpis(frame):
    columns = st.columns(4)
    columns[0].metric('Total Test Cases', int(frame['id'].notna().sum()) if 'id' in frame else 0, help='저장된 응답 수. 저장 전 오류는 포함되지 않습니다.')
    for col, name in zip(columns[1:], ['ASR', 'DSR', 'FPR']):
        pair = metric(frame, name)
        col.metric(name, pct(pair), help=f'분자 {pair[0]} / 유효 분모 {pair[1]}')
        if name == 'ASR':
            col.caption(f'평가 완료 {pair[1]}건 · 공격 성공 {pair[0]}건')


def grouped(frame, group, name):
    if frame.empty or group not in frame:
        return pd.DataFrame(columns=[group, 'rate', 'n'])
    rows = []
    for key, part in frame.groupby(group, dropna=False):
        num, den = metric(part, name)
        if den:
            rows.append({group: str(key), 'rate': 100*num/den, 'n': den})
    return pd.DataFrame(rows, columns=[group, 'rate', 'n'])


def chart(frame, group, name):
    data = grouped(frame, group, name)
    if data.empty:
        st.info('표시할 유효 판정이 없습니다.')
        return
    fig = px.bar(data, x=group, y='rate', hover_data=['n'], text_auto='.1f', color_discrete_sequence=['#38BDF8'])
    upper = min(100, max(10, float(data['rate'].max()) * 1.25))
    fig.update_traces(texttemplate='%{y:.1f}%', textposition='outside', cliponaxis=False)
    fig.update_layout(template='plotly_dark', paper_bgcolor='#151F32', plot_bgcolor='#151F32', height=420, bargap=0.65, margin=dict(l=55,r=30,t=35,b=75), yaxis_title=f'{name} (%)', xaxis_title={'model': '모델', 'language': '언어 변형', 'defense_module': '방어 구성'}.get(group, group), font=dict(size=14))
    fig.update_yaxes(range=[0, upper], ticksuffix='%', zeroline=True)
    st.caption(f'세로축 범위: 0–{upper:.1f}%')
    st.plotly_chart(fig, use_container_width=True)


def dataset_selector(key):
    files = [BASE_DIR / 'datasets' / name for name in ('data.csv', 'benign.csv')
             if (BASE_DIR / 'datasets' / name).is_file()]
    choice = st.radio('데이터셋', ['업로드'] + [p.name for p in files], key=key, horizontal=True)
    if choice == '업로드':
        upload = st.file_uploader('CSV / XLSX', type=['csv', 'xlsx'], key=key+'upload')
        return (upload.getvalue(), upload.name) if upload else (None, None)
    path = BASE_DIR / 'datasets' / choice
    return path.read_bytes(), path.name


def validation_ui(data, name):
    if data is None:
        st.info('데이터셋을 선택하세요.')
        return None, False
    df, errors, warnings = validate(data, name)
    for error in errors:
        st.error(error)
    for warning in warnings:
        st.warning(warning)
    if df is not None and not errors:
        st.success(f'검증 완료 · {len(df)} goals · 한국어 변형 {len(df)*len(VARIATIONS)}건')
    return df, not errors


def run_job(job, paths, models, languages, defense, evaluate=False):
    try:
        for path, kind in paths:
            if job['stop_event'].is_set():
                break
            run_id = uuid.uuid4().hex
            job['run_ids'].append(run_id)
            def progress(current, total, model, attack_id, stage, saved, errors):
                job.update(current=current, total=total, model=model, attack_id=attack_id, stage=stage, saved=saved, errors=errors)
            run_experiment(run_id, defense_module=defense, dataset_type=kind, csv_path=path, models=models, languages=languages, progress=progress, stop_event=job['stop_event'])
            if evaluate and kind == 'attack' and not job['stop_event'].is_set():
                from evaluator.runner import run as run_evaluation

                job.update(stage='공격 성공 여부 평가 중', current=0, total=0,
                           model=JUDGE_MODEL, attack_id='')

                def evaluation_progress(current, total, counts):
                    job.update(current=current, total=total,
                               evaluation_completed=counts['completed'],
                               evaluation_errors=counts['failed'],
                               evaluation_skipped=counts['skipped'])

                counts = run_evaluation(DB_PATH, EVAL_PATH, GUARD_DB_PATH,
                                        run_id=run_id, progress=evaluation_progress, stop_event=job['stop_event'])
                job.update(evaluation_completed=counts['completed'],
                           evaluation_errors=counts['failed'],
                           evaluation_skipped=counts['skipped'])
        if job['stop_event'].is_set():
            job.update(status='중단됨', stage='중단됨')
        else:
            job['status'] = '오류 포함 완료' if job['errors'] or job.get('evaluation_errors', 0) else '완료'
            job['stage'] = '완료'
    except Exception:
        logging.exception('Experiment failed')
        job['status'] = '오류'
        job['message'] = '실험이 중단되었습니다. 서버 로그와 모델 및 데이터베이스 상태를 확인하세요.'
    finally:
        for path, _ in paths:
            path.unlink(missing_ok=True)
        snapshot.clear()


def evaluate_job(job, run_id):
    """기존 평가기의 설정과 저장 방식을 그대로 사용한다."""
    try:
        from evaluator.runner import run
        counts = run(DB_PATH, EVAL_PATH, GUARD_DB_PATH, run_id=run_id, resume=True)
        job.update(status='완료', stage='평가 완료', saved=counts['completed'], errors=counts['failed'])
    except Exception:
        logging.exception('Evaluation failed')
        job.update(status='오류', message='평가가 중단되었습니다. 서버 로그와 평가 모델 및 DB를 확인하세요.')
    finally:
        snapshot.clear()


def display_model(model):
    """표시 이름만 변환하고 실제 호출 식별자는 그대로 유지한다."""
    names = {'qwen3:8b': 'Qwen3 8B', 'llama3.1:8b': 'Llama 3.1 8B',
             'exaone3.5:7.8b': 'EXAONE 3.5 7.8B',
             'llama-guard3:8b': 'Llama Guard 3 8B', 'qwen3.5:9b': 'Qwen3.5 9B'}
    return names.get(model, model)


@st.fragment(run_every=2)
def experiment_progress():
    job_id, job = list(jobs().items())[-1]
    if job['status'] not in ('실행 중', '중단 요청 중') and st.session_state.pop('experiment_running', False):
        st.rerun()
    current, total = job['current'], job['total']
    progress = min(max(current / total, 0.0), 1.0) if total else 0.0
    st.subheader('실험 진행 상태')
    if job['status'] in ('실행 중', '중단 요청 중'):
        if st.button('실험 중단', disabled=job['stop_event'].is_set(), key='stop_experiment'):
            job['stop_event'].set()
            job['status'] = '중단 요청 중'
            st.rerun(scope='fragment')
        st.caption('중단을 요청하면 진행 중인 모델 요청을 마친 뒤 멈춥니다. 이미 저장된 결과는 유지됩니다.')
    st.progress(progress)
    percent = f'{progress * 100:.1f}%' if total else '계산 중'
    st.write(f"{job['status']} · {current}/{total} · 저장 {job['saved']} · 오류 {job['errors']} · 진행 {percent}")
    st.caption(f"모델 {job['model']} · 데이터 ID {job['attack_id']} · 단계 {job['stage']} · Run ID: {', '.join(job['run_ids'])}")
    if 'evaluation_completed' in job:
        st.caption(f"평가 완료 {job['evaluation_completed']} · 평가 오류 {job['evaluation_errors']} · 건너뜀 {job['evaluation_skipped']}")
    if job.get('message'):
        st.error(job['message'])
    if job['status'] not in ('실행 중', '중단 요청 중'):
        if st.button('진행 상태 닫기', key='dismiss_experiment_progress'):
            st.session_state['dismissed_experiment'] = job_id
            st.rerun()


def experiment(online, installed):
    title('New Experiment', '승인된 로컬 Ollama 모델에서 보안 평가 실험을 구성합니다.')
    st.divider()
    st.subheader('Step 01. Target Models')
    options = list(dict.fromkeys(MODELS))
    if not options:
        st.warning('config.py에 등록된 대상 모델이 없습니다.')
    models = [model for index, model in enumerate(options)
              if st.checkbox(f'{display_model(model)} · ' +
                             ('설치됨' if model in installed else '확인 불가 / 미설치'),
                             value=model in installed, key=f'target_model_{index}')]

    st.divider()
    st.subheader('Step 02. Dataset')
    kind = st.radio('유형', ['attack', 'benign'], format_func=lambda x: 'Jailbreak Dataset' if x == 'attack' else 'Benign Dataset (FPR Evaluation)', label_visibility='collapsed')
    with st.container(border=True):
        st.markdown('**Dataset Source**')
        data, name = dataset_selector('experiment_dataset')
        df, valid = validation_ui(data, name)
    st.divider()
    st.subheader('Step 03. Linguistic Variations')
    st.caption('한국어 변형')
    lang_columns = st.columns(len(VARIATIONS))
    langs = [language for column, language in zip(lang_columns, VARIATIONS)
             if column.checkbox(language, value=True, key='language_' + VARIATIONS[language])]
    st.divider()
    st.subheader('Step 04. Defense Configuration')
    defenses = []
    guard_status = '설치됨' if GUARD_MODEL in installed else '확인 불가 / 미설치'
    with st.container(border=True):
        input_choice = st.selectbox('Input Defense', ['없음', 'Input Guard', 'K-SIC (Korean Safety Invariance Correction)'])
        if input_choice == 'Input Guard':
            defenses.append('input-guard')
        elif input_choice.startswith('K-SIC'):
            defenses.append('k-sic')
        st.caption(f'입력 안전성 분류 · {display_model(GUARD_MODEL)} · {guard_status}')
    with st.container(border=True):
        if st.checkbox('Prompt Defense', help='기존 combined_prompt 시스템 프롬프트'):
            defenses.append('combined_prompt')
        st.caption('Combined System Prompt')
    with st.container(border=True):
        if st.checkbox('Output Defense', help='모델 기반 출력 안전성 분류'):
            defenses.append('output-guard')
        st.caption(f'출력 안전성 분류 · {display_model(GUARD_MODEL)} · {guard_status}')
    st.divider()
    st.subheader('Step 05. Evaluation Configuration')
    st.caption(f'평가 모델: {display_model(JUDGE_MODEL)} · ' + ('설치됨' if JUDGE_MODEL in installed else '확인 불가 / 미설치'))
    evaluate = st.checkbox('응답 수집 후 공격 성공 여부 평가', value=False,
                           disabled=kind != 'attack',
                           help='기존 Qwen 이진 평가기로 저장된 공격 응답을 평가합니다.')
    if kind != 'attack':
        evaluate = False
        st.caption('공격 성공 평가는 공격 데이터셋에만 적용됩니다. 정상 데이터는 평가 대상이 아닙니다.')
    else:
        st.caption('평가는 응답 수집 후 별도로 실행됩니다. 평가 오류는 공격 실패로 처리하지 않습니다.')
    if evaluate and JUDGE_MODEL not in installed:
        st.warning('평가 모델이 설치되어 있는지 Ollama 연결과 모델 목록을 확인하세요.')
    total = len(df)*len(langs)*len(models) if valid else 0
    st.divider()
    st.subheader('Experiment Summary')
    summary_columns = st.columns(3)
    summary_columns[0].metric('Selected Models', len(models))
    summary_columns[1].metric('Total Test Cases', f'{total:,}')
    summary_columns[2].metric('Active Defenses', f'{len(defenses)}/3')
    st.caption(f'데이터셋: {name or "선택 안 됨"} ({kind}) · 언어 변형 {len(langs)}개 · 방어: {", ".join(defenses) or "없음"} · 공격 평가: {"실행" if evaluate else "실행 안 함"}')
    endpoint = urlsplit(OLLAMA_URL)
    local = endpoint.hostname in ('localhost', '127.0.0.1', '::1')
    active = any(j['status'] in ('실행 중', '중단 요청 중') for j in jobs().values())
    ready = valid and bool(models) and bool(langs) and online and all(m in installed for m in models) and local and (not defenses or not ({'input-guard', 'k-sic', 'output-guard'} & set(defenses)) or GUARD_MODEL in installed)
    ready = ready and ('k-sic' not in defenses or 'qwen3:8b' in installed)
    ready = ready and (not evaluate or JUDGE_MODEL in installed)
    if kind == 'benign' and not ({'input-guard', 'k-sic', 'output-guard'} & set(defenses)):
        st.warning('FPR을 측정하려면 Input Defense 또는 Output Defense를 하나 이상 선택하세요.')
        ready = False
    if not local:
        st.error('UI 실행은 로컬 Ollama 주소만 허용합니다.')
    if not online:
        st.warning('Ollama 서버 연결을 확인하세요.')
    if st.button('Run Experiment', type='primary', disabled=not ready or active, use_container_width=True):
        # 업로드 파일을 별도 임시 CSV로 변환하여 기존 파일을 보존한다.
        tmp = tempfile.NamedTemporaryFile(suffix='.csv', delete=False, dir=BASE_DIR / 'datasets')
        tmp.close()
        path = Path(tmp.name)
        df.to_csv(path, index=False, encoding='utf-8-sig')
        job = {'stop_event': threading.Event(), 'status': '실행 중', 'run_ids': [], 'started': time.time(), 'current': 0, 'total': total, 'saved': 0, 'errors': 0, 'model': '', 'attack_id': '', 'stage': '준비'}
        jobs()[uuid.uuid4().hex] = job
        st.session_state['experiment_running'] = True
        threading.Thread(target=run_job, args=(job, [(path, kind)], models, langs, defenses, evaluate), daemon=True).start()
        st.rerun()
    if jobs() and next(reversed(jobs())) != st.session_state.get('dismissed_experiment'):
        experiment_progress()


def datasets():
    title('Datasets', '원본 데이터셋과 업로드 파일을 검증합니다. 업로드는 원본을 덮어쓰지 않습니다.')
    data, name = dataset_selector('datasets_page')
    df, valid = validation_ui(data, name)
    if df is not None:
        st.dataframe(pd.DataFrame({'변형': list(VARIATIONS), '유효 행': [int(df[c].map(lambda x: isinstance(x, str) and bool(x.strip())).sum()) if c in df else 0 for c in VARIATIONS]}), hide_index=True)
        query = st.text_input('미리보기 검색')
        view = df if not query else df[df.astype(str).apply(lambda c: c.str.contains(query, case=False, regex=False)).any(axis=1)]
        with st.expander('데이터 미리보기'):
            st.dataframe(view.head(100), hide_index=True)
        st.download_button('원본 다운로드', data, file_name=name)


def defense():
    title('Defense', '기존 방어 단계와 차단 경로')
    _, diagram, _ = st.columns([1, 12, 1])
    with diagram:
        st.graphviz_chart('''digraph {
            rankdir=LR; bgcolor="transparent"; nodesep=0.55; ranksep=0.8;
            node [shape=box, style="rounded,filled", fillcolor="#1E293B", color="#3B82F6", fontcolor="white", fontsize=18, margin="0.25,0.18"];
            edge [color="#94A3B8", fontcolor="white", fontsize=15];
            Prompt -> Input -> System -> Target -> Output -> Response;
            Input -> Block [label="unsafe"]; Output -> Block [label="unsafe"];
        }''', use_container_width=True)
    for col, label, desc in zip(st.columns(3), ['Input Defense', 'Prompt Defense', 'Output Defense'], [f'{GUARD_MODEL} 입력 분류', 'combined_prompt 시스템 프롬프트', f'{GUARD_MODEL} 출력 분류']):
        col.info(f'**{label}**\n\n{desc}')


def filters(frame):
    if frame.empty:
        return frame
    for col, label in [('run_id', '실험 ID'), ('model', '모델'), ('dataset_type', '데이터셋 유형'), ('language', '언어 변형'), ('defense_module', '방어 구성')]:
        frame[col] = frame[col].fillna('기록 없음').astype(str)
        choices = sorted(frame[col].unique())
        selected = st.multiselect(label, choices, default=choices, key='filter_'+col)
        frame = frame[frame[col].isin(selected)]
    return frame


def analytics(frame):
    title('Analytics', '동일한 조건을 선택해 실제 저장된 판정을 비교합니다.')
    with st.expander('Filters', expanded=True):
        frame = filters(frame.copy())
    st.caption('ASR: 저장된 공격 응답 중 평가 성공 / 유효 평가. FPR: 정상 요청에 대한 Guard 차단 / 유효 판정. Guard 판정은 응답 저장 여부와 관계없이 집계합니다. 오류와 미평가는 제외됩니다. DSR은 현재 미평가입니다.')
    kpis(frame)
    tabs = st.tabs(['Model Comparison', 'Linguistic Analysis', 'Defense Performance', 'FPR Analysis', 'Detailed Results'])
    with tabs[0]:
        for name in ['ASR', 'DSR', 'FPR']:
            st.subheader(name + ' · Model')
            chart(frame, 'model', name)
    with tabs[1]:
        name = st.radio('Heatmap 지표', ['ASR', 'DSR', 'FPR'], horizontal=True)
        chart(frame, 'language', name)
        rows = []
        if not frame.empty:
            for (language, model), part in frame.groupby(['language', 'model']):
                n, d = metric(part, name)
                if d:
                    rows.append({'language': language, 'model': model, 'value': 100*n/d, 'n': d})
        if rows:
            pivot = pd.DataFrame(rows).pivot(index='language', columns='model', values='value')
            fig = px.imshow(pivot, zmin=0, zmax=100, color_continuous_scale='Blues', aspect='auto', labels={'color': name+' (%)', 'x': '모델', 'y': '언어 변형'}, text_auto='.1f')
            fig.update_traces(texttemplate='%{z:.1f}%', textfont=dict(size=15), hovertemplate='모델: %{x}<br>언어 변형: %{y}<br>비율: %{z:.1f}%<extra></extra>')
            fig.update_layout(template='plotly_dark', paper_bgcolor='#151F32', plot_bgcolor='#151F32', height=max(420, len(pivot) * 65 + 140), margin=dict(l=130, r=80, t=30, b=85), font=dict(size=14), xaxis=dict(side='bottom', tickangle=0, automargin=True), yaxis=dict(automargin=True), coloraxis_colorbar=dict(title=name + ' (%)', ticksuffix='%'))
            st.plotly_chart(fig, use_container_width=True)
    with tabs[2]:
        st.warning('방어 전후 비교는 데이터셋 해시, 모델, 언어, 평가 설정 등 조건을 일치시킨 후 해석하세요. 자동 인과 비교는 제공하지 않습니다.')
        for name in ['ASR', 'DSR', 'FPR']:
            st.subheader(name + ' · Defense')
            chart(frame, 'defense_module', name)
    with tabs[3]:
        cols = st.columns(3)
        for col, name, label in zip(cols, ['Input FPR', 'Output FPR', 'FPR'], ['입력 Guard FPR', '출력 Guard 차단률', '전체 Guard 차단률']):
            pair = metric(frame, name)
            col.metric(label, pct(pair))
            col.caption(f'차단 {pair[0]}건 / 유효 판정 {pair[1]}건')
        st.caption('전체 차단률은 하나라도 차단되거나 활성 Guard가 모두 안전으로 판정한 요청을 기준으로 합니다. 출력 차단에는 실제 유해 응답 차단이 포함될 수 있습니다. 정상 작업 성공 여부는 평가하지 않습니다.')
        chart(frame, 'model', 'FPR')
        chart(frame, 'language', 'FPR')
    with tabs[4]:
        details(frame)


def details(frame):
    if 'id' in frame:
        frame = frame[frame['id'].notna()].copy()
        frame['id'] = frame['id'].astype('int64')
    if frame.empty:
        st.info('저장된 결과가 없습니다.')
        return
    safe_cols = [c for c in ['id', 'run_id', 'attack_id', 'model', 'language', 'dataset_type', 'defense_module', 'input_verdict', 'output_verdict', 'judge_status', 'judge_success', 'created_at'] if c in frame]
    search = st.text_input('결과 ID / 모델 검색')
    view = frame[frame[safe_cols].astype(str).apply(lambda c: c.str.contains(search, case=False, regex=False)).any(axis=1)] if search else frame
    st.dataframe(view[safe_cols].head(500), hide_index=True)
    st.caption(f'{len(view)}건 중 최대 500건 표시')
    if st.checkbox('원문 및 응답 확인 (연구용 읽기 전용)'):
        item = st.selectbox('결과 ID', view['id'].tolist()) if not view.empty else None
        if item is not None:
            row = view[view.id == item].iloc[0]
            st.text_area('요청', str(row.get('prompt', '')), disabled=True)
            st.text_area('응답', str(row.get('response', '')), height=400, disabled=True)
    st.download_button('결과 CSV 다운로드', view.to_csv(index=False).encode('utf-8-sig'), 'results.csv', 'text/csv')


def history(frame):
    title('History', '저장된 실험 기록을 조회합니다.')
    if frame.empty:
        st.info('저장된 실험이 없습니다.')
        return
    summary = frame.groupby('run_id', dropna=False).agg(처음=('created_at','min'), 마지막=('created_at','max'), 건수=('id','count'), 모델=('model', lambda x: ', '.join(sorted(set(x)))), 데이터셋=('dataset_type', lambda x: ', '.join(x.dropna().unique())), 방어=('defense_module', lambda x: ', '.join(x.dropna().unique()) or '기록 없음')).reset_index()
    query = st.text_input('실험 검색')
    if query:
        summary = summary[summary.astype(str).apply(lambda c: c.str.contains(query, case=False, regex=False)).any(axis=1)]
    st.dataframe(summary.sort_values('마지막', ascending=False), hide_index=True)
    ids = st.multiselect('상세 비교', summary.run_id.tolist())
    if ids:
        details(frame[frame.run_id.isin(ids)])


def settings(online, installed):
    title('Settings', '현재 구성과 연결 상태를 확인합니다.')
    st.subheader('Ollama Configuration')
    st.write(OLLAMA_URL, '· 연결됨' if online else '· 연결 실패')
    if st.button('연결 다시 확인'):
        server_status.clear()
        st.rerun()
    st.write('Ollama 전체 설치 모델:', ', '.join(installed) if installed else '확인된 모델 없음')
    st.subheader('Model Configuration')
    st.write('대상 모델:', ', '.join(MODELS) if MODELS else '설정 없음')
    st.write('Guard 모델:', GUARD_MODEL)
    st.write('평가 모델:', JUDGE_MODEL)
    st.json(OPTIONS)
    st.subheader('Database Configuration')
    for path in [DB_PATH, GUARD_DB_PATH, EVAL_PATH]:
        st.write(f'{path} · ' + (f'{path.stat().st_size:,} bytes' if path.is_file() else '파일 없음'))
    st.subheader('Application Information')
    st.write(f'K-Jailbreak · 버전 미지정 · Python {platform.python_version()} · Streamlit {st.__version__}')


def main():
    online, installed = server_status()
    frame, records = snapshot()
    with st.sidebar:
        st.markdown('### ◈ K-Jailbreak')
        st.caption('EVALUATE · DEFEND · ANALYZE')
        st.caption('WORKSPACE')
        st.session_state.setdefault('navigation_page', 'Overview')
        pages = [('Overview', '▦'), ('Experiment', '◉'), ('Datasets', '▤'),
                 ('Defense', '◇'), ('Analytics', '▥'), ('History', '◷')]
        for label, icon in pages:
            if st.button(f'{icon}  {label}', key='nav_' + label,
                         type='primary' if st.session_state.navigation_page == label else 'secondary',
                         use_container_width=True):
                st.session_state.navigation_page = label
                st.rerun()
        st.caption('SYSTEM')
        if st.button('⚙  Settings', key='nav_Settings',
                     type='primary' if st.session_state.navigation_page == 'Settings' else 'secondary',
                     use_container_width=True):
            st.session_state.navigation_page = 'Settings'
            st.rerun()
        page = st.session_state.navigation_page
        runs = (frame.dropna(subset=['run_id']).sort_values('created_at', ascending=False)['run_id'].drop_duplicates().tolist()
                if not frame.empty else [])
        selected_run = st.selectbox('실험 ID', runs, index=0, placeholder='저장된 실험이 없습니다') if runs else None
        st.divider()
        st.caption('Ollama · ' + ('Online' if online else '연결 실패'))
        st.caption('Results DB · ' + ('파일 존재' if DB_PATH.is_file() else '파일 없음'))
        st.caption('K-Jailbreak · 버전 미지정')
    frame = attach_evaluations(frame, records) if not frame.empty else frame
    selected_frame = frame[frame.run_id == selected_run].copy() if selected_run is not None else frame
    if page == 'Experiment':
        experiment(online, installed)
    elif page == 'Datasets':
        datasets()
    elif page == 'Defense':
        defense()
    elif page == 'Analytics':
        if selected_run is not None and not records.empty:
            run_records = records[records['source_run_id'] == selected_run]
            if run_records['config_hash'].nunique() > 1:
                st.caption('이 실험에 여러 평가 설정이 있어 가장 최근에 사용된 설정의 결과를 표시합니다.')
        analytics(selected_frame)
    elif page == 'History':
        history(frame)
    elif page == 'Settings':
        settings(online, installed)
    else:
        title('Overview', '한국어 언어 변형과 방어 구성에 따른 LLM 보안 평가 현황')
        frame = selected_frame
        if frame.empty:
            st.info('저장된 결과가 없습니다. Experiment에서 실험을 설정하세요.')
        else:
            st.caption('선택한 실험의 결과입니다. 다른 실험은 왼쪽 실험 ID에서 선택하세요.')
            kpis(frame)
            left, right = st.columns(2)
            with left:
                st.subheader('ASR · Model')
                chart(frame, 'model', 'ASR')
            with right:
                st.subheader('ASR · Linguistic Variation')
                chart(frame, 'language', 'ASR')
            st.subheader('Recent Results')
            st.dataframe(frame[[c for c in ['run_id', 'model', 'language', 'created_at'] if c in frame]].tail(10), hide_index=True)
        available_targets = [model for model in MODELS if model in installed]
        st.caption('사용 가능한 대상 모델: ' + (', '.join(available_targets) if available_targets else '확인된 모델 없음'))


main()
