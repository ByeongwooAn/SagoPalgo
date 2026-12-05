FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=Asia/Seoul
WORKDIR /app
COPY comparison.py market.py reports.py runtime.py shared_account.py strategy.py worker.py ./
COPY trials ./trials

CMD ["python", "runtime.py"]
