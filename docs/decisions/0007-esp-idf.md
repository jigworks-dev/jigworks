# 0007 · ESP-IDF is in scope, ahead of Yocto

Status: accepted by the maintainer (Dec 2026). Changes the spec's scope ("starting with Zephyr
RTOS and embedded Linux built with Yocto") and puts ESP-IDF first in the
[Phase 2b plan](../phase2b_plan.md).

## Context

The spec covers two build systems: Zephyr now, Yocto in Phase 2b. ESP-IDF, Espressif's own
framework, is how most ESP32 firmware is built, and its users have the same problem Jigworks
solves for Zephyr: hardware tests that don't separate lab failures from code failures.

Most of what ESP-IDF support needs already exists: the `esptool` flash driver, the serial
console with the ESP32's reset handling, ESP32-C3 stations on the reference bench, and the
pytest runner. What's missing is a second build system, which Jigworks has only as a reserved
`system: yocto`.

## Decision

* ESP-IDF projects are supported like Zephyr ones: `system: esp-idf` builds, its images flashed
  by the existing esptool driver, its tests run by the test kit or the pytest runner, with the
  same records, diagnoses and gates.
* It comes first in Phase 2b (milestone 1), before simulation and Yocto: it needs no new
  hardware or Linux host, and it is small next to them.
* Adding a second build system now defines the seam every later one uses, so M1 designs it with
  Yocto's needs written down (Phase 2b plan, D24).
* Jigworks doesn't depend on ESP-IDF's own test tooling (pytest-embedded), in line with the
  spec's stance on dependencies; a small Unity helper covers ESP-IDF's unit test apps (D28).

## Consequences

* The spec's summary and Phase 2b roadmap name ESP-IDF.
* Phase 2b's gate adds an ESP-IDF project to the Yocto project and the multi-node suite.
* Phase 2b grows by about three weeks.
