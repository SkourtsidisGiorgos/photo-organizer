.PHONY: install lint format format-check typecheck test check run-gui run-cli build-gui run-bundle install-app install-desktop install-desktop-bundle

install:
	uv sync --locked --extra dev

# Install the app for this user, with an icon in the applications menu (Linux). Rerun to update.
install-app:
	packaging/install-linux.sh

# Only the icon, for the app in this folder's .venv. Rerun after moving the folder.
install-desktop:
	.venv/bin/photorganizer menu-icon

# Only the icon, for the PyInstaller bundle (run after build-gui).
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
	QT_QPA_PLATFORM=offscreen uv run pytest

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
