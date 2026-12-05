# Raspberry Pi AI HAT+ with Hailo-8

This setup targets a Raspberry Pi 5 running 64-bit Raspberry Pi OS Trixie with the 26 TOPS Hailo-8 accelerator. On the project Pi the HAT EEPROM identifies itself as `Raspberry Pi AI Hat, Model Hailo-8` and the accelerator appears on PCIe. The camera uses its own CSI connector.

## Install on the Pi

```sh
sudo apt-get update
sudo apt-get install --no-install-recommends hailo-all hailo-models python3-picamera2 python3-opencv python3-numpy
```

`hailo-all` installs the matching HailoRT runtime, Python bindings and PCIe driver from the Raspberry Pi repository. The HEF files in `hailo-models` are compiled networks for the accelerator. After the driver installation, reboot the Pi if `/dev/hailo0` has not appeared. A reboot also stops any camera server started as a transient service.

## Verify

Run from this directory as the account that will use the accelerator.

```sh
./check.sh
```

The check verifies firmware communication, the Hailo-8 model file and the system Python bindings. If the device is missing after a reboot, check `lspci -nnk -d 1e60:` for the PCI function and bound driver, then inspect `journalctl -k -b --grep=hailo` for driver or firmware errors. If access is denied, inspect the device permissions and the current user's groups.

To run YOLOv8 on the bundled research clip or the active camera preview, see the [Hailo-8 object detection experiment](https://github.com/gregoryerrl/cv-research/tree/main/hailo-8-yolov8-detection). [Raspberry Pi AI HAT hardware](https://www.raspberrypi.com/documentation/accessories/ai-hat-plus.html) · [Raspberry Pi AI software](https://www.raspberrypi.com/documentation/computers/ai.html)
