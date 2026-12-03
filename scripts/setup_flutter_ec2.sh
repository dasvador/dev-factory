#!/bin/bash
# EC2 Flutter/Android SDK Setup Script
# Target: Ubuntu 22.04+ (EC2)
# Purpose: Android APK builds only (no iOS)
#
# Usage: sudo bash scripts/setup_flutter_ec2.sh
# Disk required: ~8GB
# Recommended instance: t3.medium or larger (2 vCPU, 4GB+ RAM)

set -e

ANDROID_HOME="/opt/android-sdk"
FLUTTER_HOME="/opt/flutter"
CMDLINE_TOOLS_VERSION="11076708"  # Latest as of 2025
PROFILE_SCRIPT="/etc/profile.d/flutter.sh"

echo "=== EC2 Flutter/Android SDK Setup ==="
echo ""

# -----------------------------------------------
# 1. System dependencies
# -----------------------------------------------
echo "[1/7] Installing system dependencies..."
apt-get update -qq
apt-get install -y -qq \
    openjdk-17-jdk \
    git \
    curl \
    unzip \
    xz-utils \
    lib32stdc++6 \
    libglu1-mesa \
    > /dev/null 2>&1

echo "  Java: $(java -version 2>&1 | head -1)"

# -----------------------------------------------
# 2. Android SDK command-line tools
# -----------------------------------------------
echo "[2/7] Installing Android SDK command-line tools..."
mkdir -p "${ANDROID_HOME}/cmdline-tools"

if [ ! -d "${ANDROID_HOME}/cmdline-tools/latest" ]; then
    cd /tmp
    curl -sS -o cmdline-tools.zip \
        "https://dl.google.com/android/repository/commandlinetools-linux-${CMDLINE_TOOLS_VERSION}_latest.zip"
    unzip -q cmdline-tools.zip
    mv cmdline-tools "${ANDROID_HOME}/cmdline-tools/latest"
    rm cmdline-tools.zip
    echo "  Android SDK command-line tools installed"
else
    echo "  Android SDK command-line tools already installed"
fi

# -----------------------------------------------
# 3. Android SDK packages
# -----------------------------------------------
echo "[3/7] Installing Android SDK packages..."
export ANDROID_HOME="${ANDROID_HOME}"
export PATH="${ANDROID_HOME}/cmdline-tools/latest/bin:${ANDROID_HOME}/platform-tools:${PATH}"

yes | sdkmanager --licenses > /dev/null 2>&1 || true

sdkmanager --install \
    "platform-tools" \
    "platforms;android-34" \
    "build-tools;34.0.0" \
    > /dev/null 2>&1

echo "  Installed: platform-tools, platforms;android-34, build-tools;34.0.0"

# -----------------------------------------------
# 4. Flutter SDK
# -----------------------------------------------
echo "[4/7] Installing Flutter SDK..."
if [ ! -d "${FLUTTER_HOME}" ]; then
    git clone -q --depth=1 -b stable https://github.com/flutter/flutter.git "${FLUTTER_HOME}"
    echo "  Flutter SDK cloned (stable)"
else
    cd "${FLUTTER_HOME}"
    git pull -q
    echo "  Flutter SDK updated"
fi

export PATH="${FLUTTER_HOME}/bin:${PATH}"

# Disable analytics
flutter config --no-analytics > /dev/null 2>&1 || true
dart --disable-analytics > /dev/null 2>&1 || true

# -----------------------------------------------
# 5. Accept Flutter Android licenses
# -----------------------------------------------
echo "[5/7] Accepting Android licenses..."
yes | flutter doctor --android-licenses > /dev/null 2>&1 || true

# -----------------------------------------------
# 6. Pre-cache Android artifacts
# -----------------------------------------------
echo "[6/7] Pre-caching Android build artifacts..."
flutter precache --android > /dev/null 2>&1

# -----------------------------------------------
# 7. Environment variables (persist)
# -----------------------------------------------
echo "[7/7] Setting up environment variables..."
cat > "${PROFILE_SCRIPT}" << 'ENVEOF'
export ANDROID_HOME="/opt/android-sdk"
export FLUTTER_HOME="/opt/flutter"
export PATH="${FLUTTER_HOME}/bin:${ANDROID_HOME}/cmdline-tools/latest/bin:${ANDROID_HOME}/platform-tools:${PATH}"
ENVEOF

chmod +x "${PROFILE_SCRIPT}"

# Make flutter accessible to all users
chmod -R a+rx "${FLUTTER_HOME}"
chmod -R a+rx "${ANDROID_HOME}"

# -----------------------------------------------
# Verification
# -----------------------------------------------
echo ""
echo "=== Verification ==="
echo ""
flutter doctor -v 2>&1 | grep -E '(Flutter|Android|Java)' || true
echo ""
echo "Flutter: $(flutter --version --machine 2>/dev/null | grep -o '"version":"[^"]*"' || echo 'installed')"
echo "Android SDK: ${ANDROID_HOME}"
echo ""
echo "=== Setup complete ==="
echo "Run 'source ${PROFILE_SCRIPT}' or re-login to apply PATH changes."
