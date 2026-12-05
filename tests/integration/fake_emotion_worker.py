"""AI 레포의 감정 워커를 그대로 띄우되, 모델 추론만 키워드 기반 가짜 함수로 바꾼다.

큐 수신·삭제·재시도·DLQ, DB 저장 로직은 실제 코드(ai.infra.mq_emotion)를 쓴다.
본문에 POISON 이 들어 있으면 항상 실패해 DLQ 경로를 검증할 수 있다.
"""
import os
import sys

sys.path.insert(0, os.environ["AI_DIR"])

import ai.infra.mq_emotion as emo  # noqa: E402

RULES = [("슬프", "슬픔"), ("화나", "분노"), ("불안", "불안"), ("놀라", "놀람"), ("상처", "상처")]


async def fake_analyze(text_str):
    if "POISON" in text_str:
        raise RuntimeError("simulated model failure")
    for keyword, label in RULES:
        if keyword in text_str:
            return label, 0.87
    return "기쁨", 0.93


emo._load_emotion_model = lambda: None
emo.analyze_emotion_text = fake_analyze
emo.run("emotion")
