# syntax=docker/dockerfile:1@sha256:9857836c9ee4268391bb5b09f9f157f3c91bb15821bb77969642813b0d00518d

FROM ghcr.io/astral-sh/uv:0.13.6@sha256:af22a52f5eafef3d78e551599d405c02df61919d18028f0cea8eda93bc9986d0 AS uv

FROM python:3.13-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72 AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    UV_PROJECT_ENVIRONMENT=/opt/freshkey
ARG FRESHKEY_EXTRAS=aws
WORKDIR /src
COPY . .
RUN set -eu; \
    extras=""; \
    for extra in $(echo "$FRESHKEY_EXTRAS" | tr ',' ' '); do extras="$extras --extra $extra"; done; \
    uv sync --frozen --no-dev --no-editable $extras

FROM python:3.13-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72 AS awscli
ARG WITH_AWS_CLI=1
ARG AWS_CLI_VERSION=2.38.5
ARG AWS_CLI_KEY_FINGERPRINT=FB5DB77FD5C118B80511ADA8A6310ACC4672475C
# Debian's awscli (2.9) predates the conditional `put-object` options the s3:// journal writes with.
RUN set -eu; \
    mkdir -p /opt/aws-cli/bin; \
    if [ "$WITH_AWS_CLI" = 1 ]; then \
        apt-get update; \
        apt-get install --yes --no-install-recommends ca-certificates curl gnupg unzip; \
        case "$(dpkg --print-architecture)" in \
            amd64) arch=x86_64 ;; \
            arm64) arch=aarch64 ;; \
            *) echo "no AWS CLI v2 build for $(dpkg --print-architecture)" >&2; exit 1 ;; \
        esac; \
        export GNUPGHOME="$(mktemp -d)"; \
        gpg --batch --keyserver hkps://keyserver.ubuntu.com --recv-keys "$AWS_CLI_KEY_FINGERPRINT"; \
        url="https://awscli.amazonaws.com/awscli-exe-linux-$arch-$AWS_CLI_VERSION.zip"; \
        curl -fsSL --retry 5 -o /tmp/awscli.zip.sig "$url.sig"; \
        curl -fsSL --retry 5 -o /tmp/awscli.zip "$url"; \
        gpg --batch --verify /tmp/awscli.zip.sig /tmp/awscli.zip; \
        unzip -q /tmp/awscli.zip -d /tmp; \
        /tmp/aws/install --install-dir /opt/aws-cli --bin-dir /opt/aws-cli/bin; \
    fi

FROM python:3.13-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72
RUN useradd --system --uid 10001 --user-group --home-dir /var/lib/freshkey --create-home freshkey
COPY --from=awscli /opt/aws-cli /opt/aws-cli
COPY --from=build /opt/freshkey /opt/freshkey
ENV PATH=/opt/freshkey/bin:/opt/aws-cli/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    FRESHKEY_HEADLESS=1 \
    FRESHKEY_CONFIG=/etc/freshkey/freshkey.yaml \
    ROTATION_STATE_DIR=/var/lib/freshkey/state
USER 10001:10001
WORKDIR /var/lib/freshkey
ENTRYPOINT ["freshkey"]
CMD ["--help"]
