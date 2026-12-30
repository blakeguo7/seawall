# The only way into and out of a user's container. See gate.py.
FROM python:3.14-slim-trixie
COPY gate.py allowlist.txt /gate/
USER nobody
EXPOSE 8765 8766 3128
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --start-interval=1s \
    CMD ["python3", "-c", "import socket; socket.create_connection(('127.0.0.1', 3128), 2)"]
ENTRYPOINT ["python3", "-u", "/gate/gate.py", "/gate/allowlist.txt"]
