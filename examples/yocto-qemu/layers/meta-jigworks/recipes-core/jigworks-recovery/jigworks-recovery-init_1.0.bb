SUMMARY = "Init for the Jigworks recovery Linux"
LICENSE = "MIT"
LIC_FILES_CHKSUM = "file://${COMMON_LICENSE_DIR}/MIT;md5=0835ade698e0bcf8506ecda2f7b4f302"

SRC_URI = "file://init"
S = "${UNPACKDIR}"

do_install() {
    install -m 0755 ${S}/init ${D}/init
}

FILES:${PN} = "/init"
RDEPENDS:${PN} = "busybox dropbear jigworks-usbnet"
