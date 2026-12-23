FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8

COPY bot.py ./

# على المنصات السحابية (Render/Railway/Fly...) اضبط WEBHOOK_URL كمتغير بيئة
# والمنصة تحدد PORT تلقائياً.
EXPOSE 8080

CMD ["python", "bot.py"]
