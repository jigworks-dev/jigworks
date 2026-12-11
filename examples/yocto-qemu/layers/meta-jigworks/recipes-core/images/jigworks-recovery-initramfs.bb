SUMMARY = "Jigworks recovery Linux: initramfs"
DESCRIPTION = "A busybox initramfs with the USB link to the bench host and an SSH server, from \
which the bench writes a board's eMMC (decision 0012, amendment 1)."
LICENSE = "MIT"

PACKAGE_INSTALL = "jigworks-recovery-init busybox dropbear jigworks-usbnet base-passwd \
    util-linux-blockdev coreutils zstd gzip"
IMAGE_FEATURES = "empty-root-password allow-empty-password allow-root-login"
IMAGE_LINGUAS = ""
IMAGE_FSTYPES = "cpio.gz"
IMAGE_NAME_SUFFIX = ""  # deployed as jigworks-recovery-initramfs-<machine>.cpio.gz
IMAGE_ROOTFS_SIZE = "8192"
IMAGE_ROOTFS_EXTRA_SPACE = "0"
NO_RECOMMENDATIONS = "1"

inherit core-image

# the initramfs only: no kernel or bootloader of its own
EXTRA_IMAGEDEPENDS = ""
