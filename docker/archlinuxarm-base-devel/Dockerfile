FROM scratch
ADD ArchLinuxARM-aarch64-latest.tar.gz /

RUN sed -i '/^\[options\]/a DisableSandbox' /etc/pacman.conf && \
    pacman-key --init && \
    pacman-key --populate archlinuxarm && \
    pacman -Syu --noconfirm && \
    pacman -S --noconfirm --needed base-devel git sudo zstd && \
    rm -rf /var/cache/pacman/pkg/*
