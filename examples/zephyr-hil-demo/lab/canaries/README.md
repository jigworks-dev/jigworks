# Canary images

Each station's canary is a known-good image whose banner proves the station can flash and boot.
Build Zephyr's hello_world once per board and copy the result here:

```sh
west build -b nrf52840dk/nrf52840 -d build/canary-nrf $ZEPHYR_BASE/samples/hello_world
cp build/canary-nrf/zephyr/zephyr.hex nrf52840dk.hex

west build -b esp32s3_devkitc/esp32s3/procpu -d build/canary-esp $ZEPHYR_BASE/samples/hello_world
cp build/canary-esp/zephyr/zephyr.bin esp32s3_devkitc.bin
```

The canary prints `Hello World! <board>`; the inventory expects `Hello World`.
