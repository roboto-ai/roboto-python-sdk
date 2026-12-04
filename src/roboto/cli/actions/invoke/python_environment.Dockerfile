# Roboto's Python environment, which `roboto actions invoke-local` builds on this machine to run a Python action in:
# the Python, analysis packages and Roboto SDK that a Python action finds on Roboto. Built for this machine's
# architecture, or the one `--platform` names.
#
# The packages come from requirements-image.lock, next to this file, which pins every one by hash for amd64 and arm64.
# The SDK is the one running `roboto actions invoke-local`: its package directory and its metadata are copied into the
# build context as `roboto_sdk/`, so the image reports the same SDK version as the machine that built it.
FROM public.ecr.aws/docker/library/python:3.13-slim@sha256:57b29a7c050c4e679e4bea572e14b3965cf4b5839de2da49d55e49ffc4024f39

ENV PYTHONUNBUFFERED=1

COPY requirements-image.lock /tmp/requirements-image.lock
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements-image.lock \
    && rm /tmp/requirements-image.lock

# Bake matplotlib's font cache, which it would otherwise build on first use.
ENV MPLCONFIGDIR=/opt/mplconfig
RUN mkdir -p /opt/mplconfig \
    && MPLBACKEND=Agg python3 -c "import matplotlib.pyplot as plt; plt.figure().savefig('/tmp/warmup.png')" \
    && rm -f /tmp/warmup.png

COPY roboto_sdk/ /usr/local/lib/python3.13/site-packages/
