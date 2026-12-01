FROM python:3.12-slim

RUN pip install --no-cache-dir "dnspython>=2.6"
COPY mock_dns.py /mock_dns.py
COPY rules.json /rules.json
ENV RULES_FILE=/rules.json

EXPOSE 53/udp
CMD ["python3", "/mock_dns.py"]
