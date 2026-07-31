.PHONY: install lint format format-check typecheck test check run-gui run-cli build-gui run-bundle install-desktop install-desktop-bundle

install:
	uv pip install -e ".[dev]"

# Register the app with the desktop (Linux): gives it a proper name + icon in the
# dock/taskbar/Alt-Tab instead of a generic Python icon. Re-run after moving the venv.
install-desktop:
	mkdir -p ~/.local/share/applications
	sed \
		-e "s|@EXEC@|$$(pwd)/.venv/bin/photorganizer-gui|" \
		-e "s|@ICON@|$$(pwd)/src/photorganizer/gui/resources/icon.png|" \
		packaging/photorganizer.desktop > ~/.local/share/applications/photorganizer.desktop
	-update-desktop-database ~/.local/share/applications

# Same, but points Exec at the PyInstaller bundle instead of the venv (run after build-gui).
install-desktop-bundle:
	mkdir -p ~/.local/share/applications
	sed \
		-e "s|@EXEC@|$$(pwd)/dist/photorganizer-gui/photorganizer-gui|" \
		-e "s|@ICON@|$$(pwd)/src/photorganizer/gui/resources/icon.png|" \
		packaging/photorganizer.desktop > ~/.local/share/applications/photorganizer.desktop
	-update-desktop-database ~/.local/share/applications

lint:
	uv run ruff check src tests

format:
	uv run ruff format src tests

format-check:
	uv run ruff format --check src tests

typecheck:
	uv run mypy src

test:
	xvfb-run -a uv run pytest || QT_QPA_PLATFORM=offscreen uv run pytest

# Everything CI runs.
check: lint format-check typecheck test

run-gui:
	uv run photorganizer-gui

run-cli:
	uv run photorganizer --help

# Build the PyInstaller one-folder bundle.
build-gui:
	uv run pyinstaller photorganizer-gui.spec --clean

# Run the PyInstaller-built binary (after build-gui).
run-bundle:
	dist/photorganizer-gui/photorganizer-gui
