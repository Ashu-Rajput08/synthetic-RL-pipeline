FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34
WORKDIR /workspace
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
ENV PYTHONPATH=/workspace:/workspace/target_repo:/workspace/pipeline PYTHONDONTWRITEBYTECODE=1
COPY target_repo/ /workspace/target_repo/
COPY target_repo/ /backend/
RUN ln -s /backend /workspace/backend
COPY pipeline/ /workspace/pipeline/
COPY tests/ /workspace/tests_supplied/
COPY pipeline/verification_tests/ /workspace/tests_generated/
CMD ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "/workspace/tests_supplied", "/workspace/pipeline/verification_tests"]
