FROM python:3.12-slim
RUN pip install --no-cache-dir paramiko==3.5.1 \
 && useradd -u 1000 -m icxav && mkdir -p /data && chown icxav /data
WORKDIR /app
COPY avswitch ./avswitch
COPY sample ./sample
COPY config.example.toml config.demo.toml ./
USER icxav
ENV ICXAV_CONFIG=/data/config.toml PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8088
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request,os;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('ICXAV_PORT','8088')+'/app.css',timeout=4)"
CMD ["python", "-m", "avswitch"]
