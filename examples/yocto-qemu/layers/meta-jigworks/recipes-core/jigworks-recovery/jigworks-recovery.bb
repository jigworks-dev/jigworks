SUMMARY = "Jigworks recovery Linux: FIT image"
DESCRIPTION = "The board's kernel, device tree and the recovery initramfs in one FIT image, \
which U-Boot loads from the end of the eMMC with mmc read and starts with bootm \
(decision 0012, amendment 1). Deployed as jigworks-recovery-<machine>.itb."
LICENSE = "MIT"
LIC_FILES_CHKSUM = "file://${COMMON_LICENSE_DIR}/MIT;md5=0835ade698e0bcf8506ecda2f7b4f302"

inherit deploy nopackages

DEPENDS = "u-boot-tools-native dtc-native"
do_compile[depends] += "virtual/kernel:do_deploy jigworks-recovery-initramfs:do_image_complete"

# the board's device tree (from KERNEL_DEVICETREE) and where U-Boot puts the kernel
RECOVERY_DTB ?= "${@os.path.basename(d.getVar('KERNEL_DEVICETREE').split()[0])[:-4]}-${MACHINE}.dtb"
RECOVERY_KERNEL_LOADADDR ?= "0x80400000"

do_configure[noexec] = "1"

do_compile() {
    initramfs="${DEPLOY_DIR_IMAGE}/jigworks-recovery-initramfs-${MACHINE}.cpio.gz"
    cat > ${B}/recovery.its <<ITS
/dts-v1/;
/ {
    description = "Jigworks recovery Linux for ${MACHINE}";
    #address-cells = <1>;
    images {
        kernel {
            data = /incbin/("${DEPLOY_DIR_IMAGE}/Image");
            type = "kernel"; arch = "arm64"; os = "linux"; compression = "none";
            load = <${RECOVERY_KERNEL_LOADADDR}>; entry = <${RECOVERY_KERNEL_LOADADDR}>;
        };
        fdt {
            data = /incbin/("${DEPLOY_DIR_IMAGE}/${RECOVERY_DTB}");
            type = "flat_dt"; arch = "arm64"; compression = "none";
        };
        ramdisk {
            data = /incbin/("${initramfs}");
            type = "ramdisk"; arch = "arm64"; os = "linux"; compression = "none";
        };
    };
    configurations {
        default = "recovery";
        recovery {
            kernel = "kernel"; fdt = "fdt"; ramdisk = "ramdisk";
        };
    };
};
ITS
    mkimage -f ${B}/recovery.its ${B}/jigworks-recovery.itb
}

do_deploy() {
    install -m 0644 ${B}/jigworks-recovery.itb ${DEPLOYDIR}/jigworks-recovery-${MACHINE}.itb
}
addtask deploy after do_compile before do_build
