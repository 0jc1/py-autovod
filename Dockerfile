# This is a temporary file right now it will not work for this project

# Build from python slim image
FROM python:3.13-slim

# Set ENV variables
ENV TZ=America/New_York
ENV DEBIAN_FRONTEND=noninteractive

# Default display to :99
ENV DISPLAY=:99

# Install other dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    dos2unix \
    python3-pip \ 
    git \
    tzdata \
    xvfb \
    ffmpeg \
    streamlink \
&& rm -rf /var/lib/apt/lists/*

# Install python dependencies from pyproject.toml. Only that file is copied
# here, so this (large) layer is rebuilt when dependencies change, not on
# every source edit.
COPY pyproject.toml /app/pyproject.toml
RUN python -c "import tomllib; print('\n'.join(tomllib.load(open('/app/pyproject.toml', 'rb'))['project']['dependencies']))" > /tmp/requirements.txt \
    && pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

# CD into app
WORKDIR /app
COPY . .

# Make the entrypoint executable
RUN dos2unix entrypoint.sh && \
    chmod +x entrypoint.sh

# Set the entrypoint to our entrypoint.sh
ENTRYPOINT ["/app/entrypoint.sh"]
