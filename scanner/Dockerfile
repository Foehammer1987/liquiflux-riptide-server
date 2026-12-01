# Liquiflux Riptide scanner for Unraid (NVIDIA GPU through the NVIDIA container runtime).
# Build from the repository root: docker build -f scanner/Dockerfile .
# Base image pinned by digest; Python packages pinned by sha256 (requirements.lock).
FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1
COPY scanner/requirements.lock /tmp/requirements.lock
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --require-hashes --no-deps --only-binary=:all: -r /tmp/requirements.lock \
 && /opt/venv/bin/pip uninstall -y pip \
 && find /opt/venv -name '__pycache__' -prune -exec rm -rf {} +
COPY scanner/fetch_models.py /tmp/fetch_models.py
RUN python -I /tmp/fetch_models.py /models  && chmod -R a+rX,go-w /opt/venv /models

FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
# No pip, no compiler, no shell tools added. Runs as the user compose gives it (99:100 on Unraid).
RUN pip uninstall -y pip setuptools wheel 2>/dev/null; rm -rf /root/.cache
COPY --from=build /opt/venv /opt/venv
COPY --from=build /models /models
COPY --chmod=0755 scanner/riptide_scan.py scanner/riptide_env.py scanner/overrides.txt scanner/daemon.py scanner/importer.py /app/
ENV PATH=/opt/venv/bin:/usr/local/bin:/usr/bin:/bin \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp \
    ORT_DISABLE_TELEMETRY=1 \
    NVIDIA_DRIVER_CAPABILITIES=compute,utility \
    LD_LIBRARY_PATH=/opt/venv/lib/python3.13/site-packages/nvidia/cudnn/lib:/opt/venv/lib/python3.13/site-packages/nvidia/cublas/lib:/opt/venv/lib/python3.13/site-packages/nvidia/cuda_runtime/lib:/opt/venv/lib/python3.13/site-packages/nvidia/cuda_nvrtc/lib:/opt/venv/lib/python3.13/site-packages/nvidia/cufft/lib:/opt/venv/lib/python3.13/site-packages/nvidia/curand/lib:/opt/venv/lib/python3.13/site-packages/nvidia/nvjitlink/lib
RUN python -I -c "import av, cv2, numpy, onnxruntime, requests; print('imports ok', onnxruntime.__version__, onnxruntime.get_available_providers())"
USER 99:100
WORKDIR /app
HEALTHCHECK --interval=2m --timeout=10s --start-period=5m CMD ["python", "-I", "-c", "import json,time,sys; s=json.load(open('/data/status/status.json')); t=time.mktime(time.strptime(s['updated'],'%Y-%m-%dT%H:%M:%SZ'))-time.timezone; sys.exit(0 if s.get('state')!='error' and time.time()-t<7200 else 1)"]
ENTRYPOINT ["python", "/app/daemon.py"]
