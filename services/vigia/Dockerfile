# Contexto de construcción: services/
# Vigía: reglas de seguridad encima de Frigate (merodeo, horario, casa sola, zonas, cámara
# tapada/movida, vehículos que regresan) + postura (trepar) y descripción con IA local opcionales.
#   POSE=1 → instala YOLO-pose (ultralytics, ~1.5 GB con PyTorch CPU; en la PC).
FROM python:3.12-slim
ARG POSE=0
WORKDIR /app
COPY vigia/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && if [ "$POSE" = "1" ]; then \
         apt-get update && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 && rm -rf /var/lib/apt/lists/* && \
         pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch torchvision && \
         pip install --no-cache-dir ultralytics ; fi
COPY common/homelab_common.py /app/
COPY vigia/vigia /app/vigia
ENV PYTHONUNBUFFERED=1
EXPOSE 5080
CMD ["python", "-m", "vigia"]
