FROM python:3.13-slim
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && pip install --no-cache-dir -r requirements.txt

COPY app.py tutor.py voice.py geo_context.py session_logger.py learning_optimizer.py ingest_lessons.py mcp_server.py SKILLS.md ./
COPY templates ./templates
COPY activities ./activities
COPY data ./data

ENV PORT=8080
EXPOSE 8080
CMD ["sh", "-c", "gunicorn --bind 0.0.0.0:${PORT} --workers 1 --threads 4 --timeout 180 app:app"]
