import os
from dotenv import load_dotenv

# .env 파일 로드
load_dotenv()

# JWT 설정
# 기본값을 두지 않는다. 코드에 적힌 키로 서버가 뜨면 누구나 아무 사용자의 토큰을 만들 수 있다.
SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError("SECRET_KEY 환경변수가 필요합니다.")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", 60))

# SMTP 설정
SMTP_USER = os.getenv("SMTP_USER")          # 예: yourname@gmail.com
SMTP_PASS = os.getenv("SMTP_PASS")          # 예: 앱 비밀번호
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
