FROM python:3.12-slim
WORKDIR /app
COPY common/requirements.txt /tmp/common-requirements.txt
COPY services/monocle/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r /tmp/common-requirements.txt -r requirements.txt
COPY common ./common
COPY services/monocle .
# Install agy and patch its eligibility, unified-login and auth-validator gates with the vendored agy-manager.
RUN apt-get update && apt-get install -y --no-install-recommends util-linux curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- --dir /usr/local/bin \
    && chmod 755 /usr/local/bin/agy \
    && python3 /app/common/vendor/eligibility-antigravity-patcher/manager.py --path-cli /usr/local/bin/agy patch cli \
    && python3 /app/common/vendor/eligibility-antigravity-patcher/manager.py --path-extension /usr/local/bin/agy patch extension \
    && rm -f /usr/local/bin/agy.agybak \
    && groupadd -g 10001 arrodes && useradd -m -d /home/codex -u 10001 -g 10001 arrodes \
    && python -c "from pathlib import Path; from openai_codex.client import CodexConfig, _resolve_codex_bin; Path('/usr/local/bin/codex-native').symlink_to(_resolve_codex_bin(CodexConfig()))"
COPY common/codex-worker /usr/local/bin/codex-worker
RUN chmod 755 /usr/local/bin/codex-worker && chmod -R a+rX /app/common
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
