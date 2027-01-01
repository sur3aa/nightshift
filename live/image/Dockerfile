# A small stand-in for the golden image: Ubuntu with the packages the installer expects, so nothing
# has to be downloaded on the PC. Tailscale is replaced by a script, because a real one needs an account.
FROM ubuntu:24.04
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      systemd systemd-sysv dbus sudo iproute2 openssh-server python3 python3-venv python3-pip jq curl ca-certificates gnupg \
 && rm -f /etc/ssh/ssh_host_*
COPY tailscale tailscaled.service /tmp/deb/
RUN cd /tmp/deb && mkdir -p p/DEBIAN p/usr/bin p/usr/lib/systemd/system \
 && install -m 755 tailscale p/usr/bin/tailscale && install -m 644 tailscaled.service p/usr/lib/systemd/system/ \
 && printf 'Package: tailscale\nVersion: 0-standin\nArchitecture: all\nMaintainer: test <test@example.com>\nDescription: stand-in\n' > p/DEBIAN/control \
 && dpkg-deb -b p standin.deb && dpkg -i standin.deb && rm -rf /tmp/deb
