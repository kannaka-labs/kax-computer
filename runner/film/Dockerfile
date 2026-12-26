# The Bloodshot disk: a root disk of its own for film projects on the build
# machines. Downloads are pinned by sum. Nothing from Bloodshot or Blood is
# run while this is built; the first compile happens in a build machine.
FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends \
      ca-certificates curl unzip xz-utils rsync gawk make python3 pkg-config util-linux file \
      clang lld libc6-dev zlib1g-dev \
      libva2 libva-drm2 libva-x11-2 libvdpau1 libdrm2 \
      libfribidi-dev libfreetype-dev libharfbuzz-dev libfontconfig-dev libpng-dev libcairo2-dev libexif-dev \
      libglu1-mesa-dev libicu-dev libwayland-dev libxcb1-dev libxkbcommon-dev libx11-dev \
      libvulkan-dev mesa-vulkan-drivers glslc \
      fontconfig fonts-dejavu-core fonts-liberation fonts-noto-core \
    && rm -rf /var/lib/apt/lists/* /usr/share/doc /usr/share/man
RUN cd /tmp && curl -fsSL --proto '=https' -o w.zip https://github.com/gfx-rs/wgpu-native/releases/download/v29.0.1.1/wgpu-linux-x86_64-release.zip \
    && echo "95a4d90c071005a98d03eab348beaa6b07e16eb00d1dcdb9f8348f75eb97ec5a  w.zip" | sha256sum -c - \
    && mkdir -p /opt/wgpu-29 && unzip -q w.zip 'include/webgpu/*' 'lib/*' -d /opt/wgpu-29 && rm w.zip
RUN cd /tmp && curl -fsSL --proto '=https' -o b.tgz https://github.com/anomalyco/bloodshot/releases/download/v0.1.1/bloodshot-source-0.1.1.tar.gz \
    && echo "07a71dce12b05cf6eaecdfd7b53761c0291294b045ffbea80108f553305e95ff  b.tgz" | sha256sum -c - \
    && mkdir -p /opt/bloodshot && tar -xzf b.tgz -C /opt/bloodshot --strip-components=1 && rm b.tgz \
    && cd /opt/bloodshot && bash scripts/install-toolchain.sh && mkdir -p target assets && chown -R 1000:1000 /opt/bloodshot
RUN userdel -r ubuntu 2>/dev/null; useradd -u 1000 -M -d /work/home -s /bin/bash builder \
    && mkdir -p /work /proc /sys /dev /tmp /run \
    && find / -xdev -perm /6000 -type f -exec chmod a-s {} + 2>/dev/null || true
# FFmpeg 8.1: the build Bloodshot's own checks pin (Ubuntu's 8.0 lacks AVFrame.alpha_mode).
RUN cd /tmp && curl -fsSL --proto '=https' --retry 3 -o f.txz https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/autobuild-2026-11-30-12-45/ffmpeg-n8.1.3-1018-g945159fc5b-linux64-gpl-shared-8.1.tar.xz \
    && echo "e74164b65c9ea1487ace76af2c1ff7b3b1476bd4d62bd584b0fd986e0a8f3222  f.txz" | sha256sum -c - \
    && mkdir f && tar -xJf f.txz -C f --strip-components=1 && cp -a f/include/. /usr/local/include/ && cp -a f/lib/lib*.so* /usr/local/lib/ \
    && install -m 755 f/bin/ffmpeg f/bin/ffprobe /usr/local/bin/ && rm -rf f f.txz && ldconfig
# Blood only looks for native headers in declared and system folders.
RUN cp -a /opt/wgpu-29/include/. /usr/local/include/ && cp -a /opt/wgpu-29/lib/libwgpu_native.* /usr/local/lib/ && ldconfig
COPY run_init.py /sbin/init
RUN chmod 755 /sbin/init
