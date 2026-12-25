FROM python:3.11-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends libimage-exiftool-perl \
    && rm -rf /var/lib/apt/lists/*

# duckdb 2.x needs AVX, and crashes on startup on CPUs without it (like the NAS Celeron J4125)
RUN pip3 install --no-cache-dir \
    "fastapi[standard]" \
    uvicorn \
    jinja2 \
    duckdb==1.5.6 \
    pandas \
    pillow \
    pyheif \
    rawpy \
    opencv-python-headless==5.0.0.93 \
    onnxruntime==1.31.1 \
    iso3166==2.1.1 \
    boto3==1.40.70

COPY scripts/fetch_face_models.py /tmp/fetch_face_models.py
RUN python3 /tmp/fetch_face_models.py /opt/face-models && rm -f /tmp/fetch_face_models.py
COPY scripts/fetch_dog_models.py /tmp/fetch_dog_models.py
RUN python3 /tmp/fetch_dog_models.py /opt/dog-models && rm -f /tmp/fetch_dog_models.py
COPY scripts/fetch_places.py /tmp/fetch_places.py
RUN python3 /tmp/fetch_places.py /opt/places && rm -f /tmp/fetch_places.py

# copy over the app
WORKDIR /src/app
COPY . /src/app/
