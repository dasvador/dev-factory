# Allowlist CONNECT proxy — the only way out of the `factory-sandbox` internal network.
FROM python:3.12-slim
COPY proxy.py /proxy.py
# the DB relay (mysql_relay.py) ships in the same image — run with a different CMD
COPY mysql_relay.py /mysql_relay.py
# and the CLI span relay (otel_relay.py): one POST path to the factory's span receiver
COPY otel_relay.py /otel_relay.py
USER nobody
ENV EGRESS_ALLOW=api.anthropic.com:443 PORT=3128
EXPOSE 3128
CMD ["python", "-u", "/proxy.py"]
