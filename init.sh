#!/bin/bash

# Dev Factory Initialization Script
# Usage: ./init.sh

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Python 3.12+ required: design_forge depends on the `mcp` package (Requires-Python >=3.10),
# which cannot be installed on Python 3.9. Override PYTHON_BIN if your interpreter differs.
PYTHON_BIN="${PYTHON_BIN:-python3.12}"
VENV_DIR="$SCRIPT_DIR/venv312"

echo "=== Dev Factory Initialization ==="
echo ""

# Check Python 3.12 is installed
if ! command -v "$PYTHON_BIN" &> /dev/null; then
    echo "Error: $PYTHON_BIN is not installed"
    echo "Please install Python 3.12 (or set PYTHON_BIN to a >=3.10 interpreter)"
    exit 1
fi

# Check Python version
PYTHON_VERSION=$("$PYTHON_BIN" --version | awk '{print $2}')
echo "Python version: $PYTHON_VERSION"

# Check if venv already exists
if [ -d "$VENV_DIR" ]; then
    echo ""
    echo "Virtual environment already exists at: $VENV_DIR"
    read -p "Do you want to recreate it? (y/N): " -n 1 -r
    echo ""
    if [[ $REPLY =~ ^[Yy]$ ]]; then
        echo "Removing existing virtual environment..."
        rm -rf "$VENV_DIR"
    else
        echo "Keeping existing virtual environment"
        echo "If you want to reinstall packages, run: pip install -r requirements.txt"
        exit 0
    fi
fi

# Create virtual environment
echo ""
echo "Creating virtual environment ($PYTHON_BIN)..."
"$PYTHON_BIN" -m venv venv312

if [ ! -d "$VENV_DIR" ]; then
    echo "Error: Failed to create virtual environment"
    exit 1
fi

echo "Virtual environment created"

# Activate virtual environment
echo ""
echo "Activating virtual environment..."
source venv312/bin/activate

# Upgrade pip
echo ""
echo "Upgrading pip..."
python -m pip install --upgrade pip

# Install requirements
echo ""
echo "Installing dependencies from requirements.txt..."
pip install -r requirements.txt

if [ $? -ne 0 ]; then
    echo ""
    echo "Error: Failed to install dependencies"
    exit 1
fi

echo ""
echo "=== Initialization Complete ==="
echo ""
echo "Next steps:"
echo "  1. Configure database connection in db_config.json"
echo "  2. Start the server: ./start.sh"
echo "  3. Access the UI at: http://localhost:8888"
echo ""
echo "To activate the virtual environment manually:"
echo "  source venv312/bin/activate"
echo ""
