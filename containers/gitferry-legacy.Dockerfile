# syntax=docker/dockerfile:1
ARG GITFERRY_BASE_IMAGE=gitferry:dev
FROM ${GITFERRY_BASE_IMAGE} AS runtime-base

FROM runtime-base AS git-build
USER 0:0
ARG GITFERRY_LEGACY_BUILD_JOBS=4
RUN test "$(git --version)" = "git version 2.56.1" \
    && apk add --no-cache build-base linux-headers curl-dev expat-dev openssl-dev pcre2-dev zlib-dev
ADD --checksum=sha256:f0b0bf89264b9bd2e1c640363e7529643989da76281600473c50745cd34a607f https://www.kernel.org/pub/software/scm/git/git-2.56.1.tar.xz /tmp/git-source.tar.xz
WORKDIR /tmp/git-source
RUN tar -xJf /tmp/git-source.tar.xz --strip-components=1 \
    && printf '%s\n' 'undefine FSMONITOR_DAEMON_BACKEND' 'undefine FSMONITOR_OS_SETTINGS' > config.mak \
    && make -j"$GITFERRY_LEGACY_BUILD_JOBS" prefix=/usr CSPRNG_METHOD=urandom \
        NO_GETTEXT=YesPlease NO_REGEX=YesPlease NO_SYS_POLL_H=1 ICONV_OMITS_BOM=Yes \
        NO_TCLTK=YesPlease NO_RUST=YesPlease USE_LIBPCRE2=YesPlease git git-remote-http \
    && install -D -s -m 755 git /out/git \
    && install -D -s -m 755 git-remote-http /out/git-remote-http \
    && install -D -m 644 COPYING /out/git-COPYING

FROM runtime-base
COPY --from=git-build /out/git /usr/bin/git
COPY --from=git-build /out/git-remote-http /usr/libexec/git-core/git-remote-http
COPY --from=git-build /out/git-COPYING /usr/share/licenses/git-legacy/COPYING
# A base loaded from a Compose integration run may contain that run's labels.
LABEL com.docker.compose.project="" \
    com.docker.compose.service="" \
    com.docker.compose.version=""
LABEL org.gitferry.git.csprng="urandom" \
    org.gitferry.git.source="https://www.kernel.org/pub/software/scm/git/git-2.56.1.tar.xz"
