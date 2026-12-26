FROM python:3.12-slim
WORKDIR /app
COPY arena.py index.html ./
ENV PORT=8080 ARENA_DB=/data/arena.db
RUN mkdir /data
EXPOSE 8080
CMD ["python","-u","arena.py"]
