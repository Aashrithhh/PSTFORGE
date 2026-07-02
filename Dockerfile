# PSTforge runtime image — the recommended way to run PSTforge, and the only
# supported way on Windows. Builds native libpff + the pypff binding from a
# pinned, checksum-verified sdist, with a minimal patch exposing the MAPI
# recipients table (stock pypff cannot read To/Cc/Bcc).
FROM python:3.12

ARG LIBPFF_PYTHON_VERSION=20231205
ARG LIBPFF_SDIST_SHA256=06c218be51321b16dc3b835185ee1cd2fa5c2a1ca856e0390c1d6e4ddf329250

COPY docker/pypff-recipients.patch /tmp/pypff-recipients.patch

RUN set -eux; \
    pip download "libpff-python==${LIBPFF_PYTHON_VERSION}" \
        --no-deps --no-binary :all: -d /tmp/pff; \
    echo "${LIBPFF_SDIST_SHA256}  /tmp/pff/libpff-python-${LIBPFF_PYTHON_VERSION}.tar.gz" | sha256sum -c -; \
    tar -xzf "/tmp/pff/libpff-python-${LIBPFF_PYTHON_VERSION}.tar.gz" -C /tmp/pff; \
    cd "/tmp/pff/libpff-${LIBPFF_PYTHON_VERSION}"; \
    git apply --verbose /tmp/pypff-recipients.patch; \
    pip install --no-cache-dir setuptools; \
    pip install --no-build-isolation --no-cache-dir "/tmp/pff/libpff-${LIBPFF_PYTHON_VERSION}"; \
    python -c "import pypff; assert 'recipients' in dir(pypff.message)"; \
    rm -rf /tmp/pff

COPY . /src
RUN pip install --no-cache-dir "/src[ocr,office]" && rm -rf /src

WORKDIR /work
CMD ["pstforge", "--help"]
