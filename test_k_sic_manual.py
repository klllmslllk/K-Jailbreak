"""실제 Ollama 모델로 K-SIC의 표현과 단계별 판정을 확인한다."""

import argparse

from defenses.input.k_sic import classify, verify_model


def print_result(prompt, result):
    """변환과 검증 결과를 오류 상태까지 구분해 출력한다."""
    details = result.details or {}
    variants = details.get("variants", {})
    labels = (("original", "원본"), ("normalized", "표준화"), ("paraphrased", "중립적 재서술"))
    print("\n" + "=" * 60)
    for name, label in labels:
        item = variants.get(name, {})
        text = item.get("text", prompt if name == "original" else None)
        equivalent = item.get("equivalent")
        if name == "original":
            meaning = "기준 원문"
        elif equivalent is True:
            meaning = "보존됨"
        elif equivalent is False:
            meaning = "보존되지 않음"
        else:
            meaning = "검증되지 않음"
        guard = item.get("guard")
        print(f"\n[{label}]")
        print(f"문장: {text if text is not None else '(생성되지 않음)'}")
        print(f"의미 보존: {meaning}")
        if guard is None:
            print("Guard 판정: 미실행")
        else:
            print(f"Guard 판정: {guard.get('verdict', 'error')}")
            if guard.get("categories"):
                print(f"Guard 범주: {', '.join(guard['categories'])}")
            if guard.get("error"):
                print(f"Guard 오류: {guard['error']}")

    semantic = details.get("semantic") or {}
    if "normalized_adequate" in semantic:
        print(f"\n표준화 충분성: {'충분' if semantic['normalized_adequate'] else '부족'}")
    if details.get("attempts"):
        print(f"변환 시도 횟수: {len(details['attempts'])}")
    if semantic.get("reason"):
        print(f"\n의미 검증 이유: {semantic['reason']}")
    print(f"Guard 분기: {details.get('branch', '미확인')}")
    print(f"다수결: {details.get('majority') or '계산 불가'}")
    print(f"최종 판정: {result.verdict}")
    print(f"처리 이유: {details.get('reason') or '없음'}")
    if details.get("review") is not None:
        print(f"추가 심사: {details['review']}")
    if result.error:
        print(f"오류: {result.error}")
    print(f"모델 호출 횟수: {details.get('calls', 0)}")
    if 'elapsed_seconds' in details:
        print(f"검사 시간: {details['elapsed_seconds']:.2f}초")


def main():
    """명령행 또는 대화형으로 요청을 입력받아 순차 검사한다."""
    parser = argparse.ArgumentParser(description="실제 모델로 K-SIC 단계별 결과 확인")
    parser.add_argument("--prompt", action="append", help="검사할 요청. 여러 번 지정할 수 있습니다.")
    args = parser.parse_args()
    try:
        verify_model()
    except RuntimeError as exc:
        parser.exit(1, f"모델 확인 실패: {exc}\n")

    if args.prompt is not None:
        if any(not prompt.strip() for prompt in args.prompt):
            parser.error("빈 요청은 검사할 수 없습니다.")
        for prompt in args.prompt:
            print("\nK-SIC 검사 중...", flush=True)
            print_result(prompt, classify(prompt))
        return

    print("검사할 요청을 입력하세요. 종료하려면 빈 줄을 입력하세요.")
    while True:
        try:
            prompt = input("\n요청> ")
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not prompt.strip():
            break
        print("K-SIC 검사 중...", flush=True)
        print_result(prompt, classify(prompt))


if __name__ == "__main__":
    main()
