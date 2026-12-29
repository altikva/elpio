# GUESS: 'pip install' is refused on a recent Debian/Ubuntu (externally managed Python); the README names neither a virtual environment, nor pipx/uv, nor the Python version it needs
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
python3 --version
uv venv venv
uv pip install --python venv/bin/python elpio==0.3.5
hash -r
which elpio
elpio version
elpio --help
elpio install --help
