# Collector and Parquet sync image.
# The investor-dashboard tree is pinned with INVDASH_REF. The default is the
# head of pull request 339 (branch cursor/hybrido-local-parquet-0600). After
# that pull request merges, rebuild with INVDASH_REF set to the merge commit
# on main: make images INVDASH_REF=<sha>
#
# This image does not listen on a port. The facade keeps the Tilt forward.

FROM golang:1.27.3-bookworm AS signing-helper

ARG SIGNING_HELPER_REF=v1.8.6
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN curl -fsSL -o /tmp/helper.tar.gz \
        "https://github.com/aws/rolesanywhere-credential-helper/archive/refs/tags/${SIGNING_HELPER_REF}.tar.gz" \
    && tar -xzf /tmp/helper.tar.gz --strip-components=1 \
    && rm /tmp/helper.tar.gz \
    && CGO_ENABLED=1 go build -trimpath -ldflags "-s -w" -o /out/aws_signing_helper .

FROM python:3.12-slim-bookworm

ARG INVDASH_REF=d90b905857eaf120f2a539acbd311688753ebc74
ARG INVDASH_REPO=https://github.com/ram290476/investor-dashboard

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl tar \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 65532 --create-home --home-dir /home/invdash invdash

COPY --from=signing-helper /out/aws_signing_helper /usr/local/bin/aws_signing_helper
RUN chmod 755 /usr/local/bin/aws_signing_helper \
    && aws_signing_helper version >/dev/null

WORKDIR /opt/investor-dashboard
RUN curl -fsSL -o /tmp/invdash.tar.gz "${INVDASH_REPO}/archive/${INVDASH_REF}.tar.gz" \
    && tar -xzf /tmp/invdash.tar.gz --strip-components=1 \
    && rm /tmp/invdash.tar.gz \
    && python -m pip install --no-cache-dir -r services/data-jobs/requirements-jobs.txt "boto3>=1.35" "awscli>=1.36" \
    && python -c "import boto3, pyarrow, polars" \
    && python services/data-jobs/scripts/local_collect.py list \
        | python -c "import json,sys; data=json.load(sys.stdin); assert len(data['collectors'])==16"

COPY scripts/invdash_collectors.py scripts/invdash_lake_seed.py scripts/invdash-mirror.py /opt/hcd/

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    AWS_EC2_METADATA_DISABLED=true \
    AWS_DEFAULT_REGION=us-west-1 \
    HOME=/home/invdash \
    LAKE_DIR=/var/lib/invdash/lake \
    INVDASH_REPO_ROOT=/opt/investor-dashboard

USER 65532
ENTRYPOINT ["python3", "/opt/hcd/invdash_collectors.py"]
CMD ["list"]
