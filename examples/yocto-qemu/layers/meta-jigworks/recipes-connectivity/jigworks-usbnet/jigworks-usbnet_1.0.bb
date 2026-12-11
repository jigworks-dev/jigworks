SUMMARY = "USB network link to the Jigworks bench host on the board's USB device port"
DESCRIPTION = "Sets the USB device port's role and starts a CDC NCM gadget with fixed MAC \
addresses, so the bench host reaches the board at a known IPv6 link-local address."
LICENSE = "MIT"
LIC_FILES_CHKSUM = "file://${COMMON_LICENSE_DIR}/MIT;md5=0835ade698e0bcf8506ecda2f7b4f302"

SRC_URI = "file://jw-usbnet file://jigworks-usbnet.init"
S = "${UNPACKDIR}"

inherit update-rc.d
INITSCRIPT_NAME = "jigworks-usbnet"
INITSCRIPT_PARAMS = "start 03 S ."

do_install() {
    install -D -m 0755 ${S}/jw-usbnet ${D}${sbindir}/jw-usbnet
    install -D -m 0755 ${S}/jigworks-usbnet.init ${D}${sysconfdir}/init.d/jigworks-usbnet
}

RDEPENDS:${PN} = "iproute2-ip"
