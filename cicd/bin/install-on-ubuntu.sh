#! /bin/bash
# This script is intended to run on a new ubuntu instance to set it up 
# Sets up an edge-endpoint environment.
# It is tested in the CICD pipeline to install the edge-endpoint on a new 
# g4dn.xlarge EC2 instance with Ubuntu 22.04LTS.

# As a user-data script on ubuntu, this file probably lands at
# /var/lib/cloud/instance/user-data.txt
echo "Setting up Groundlight Edge Endpoint.  Follow along at /var/log/cloud-init-output.log" > /etc/motd

echo "Starting cloud init.  Uptime: $(uptime)"

# Set up signals about the status of the installation
mkdir -p /opt/groundlight/ee-install-status
touch /opt/groundlight/ee-install-status/installing
SETUP_COMPLETE=0
record_result() {
    # Remove temporary git credentials on both success and failure.
    if [ -n "${GIT_CREDENTIAL_FILE:-}" ]; then
        rm -f "${GIT_CREDENTIAL_FILE}"
    fi
    if [ "$SETUP_COMPLETE" -eq 0 ]; then
        echo "Setup failed at $(date)"
        touch /opt/groundlight/ee-install-status/failed
        echo "Groundlight Edge Endpoint setup FAILED.  See /var/log/cloud-init-output.log for details." > /etc/motd
    else
        echo "Setup complete at $(date)"
        echo "Groundlight Edge Endpoint setup complete.  See /var/log/cloud-init-output.log for details." > /etc/motd
        touch /opt/groundlight/ee-install-status/success
    fi
    # Remove "installing" at the end to avoid a race where there is no status
    rm -f /opt/groundlight/ee-install-status/installing
}
trap record_result EXIT

set -e  # Exit on error of any command.

wait_for_apt_lock() {
    # We wait for any apt or dpkg processes to finish to avoid lock collisions
    # Unattended-upgrades can hold the lock and cause the install to fail
    while sudo fuser /var/lib/dpkg/lock-frontend >/dev/null 2>&1; do
        echo "Another apt/dpkg process is running. Waiting for it to finish..."
        sleep 5
    done
}

# Ubuntu AMIs default to the regional EC2 mirror, which has had multi-hour slowdowns that
# push this install past the CI timeout. archive.ubuntu.com is served through a CDN.
sudo sed -i -E 's#http://[a-z0-9-]+\.ec2\.archive\.ubuntu\.com#http://archive.ubuntu.com#' /etc/apt/sources.list

# Install basic tools
wait_for_apt_lock
sudo apt update
wait_for_apt_lock
sudo apt install -y \
    git \
    vim \
    tmux \
    make \
    htop \
    curl \
    wget \
    tree \
    bash-completion \
    ffmpeg

# Download the edge-endpoint code from the private GHEC source of truth.
# Token is the short-lived workflow GITHUB_TOKEN, injected by Pulumi into user-data
# (same pattern as GROUNDLIGHT_API_TOKEN). Needed because PR merge commits only
# exist in axon-groundlight/edge-endpoint, not the public mirror.
CODE_BASE=/opt/groundlight/src/
mkdir -p ${CODE_BASE}
cd ${CODE_BASE}
GITHUB_REPO_TOKEN="__GITHUBREPOTOKEN__"
if [ "${GITHUB_REPO_TOKEN:0:14}" = "__GITHUBREPOTO" ]; then
    echo "ERROR: GITHUBREPOTOKEN placeholder was not substituted by the launching script."
    exit 1
fi
if [ -z "${GITHUB_REPO_TOKEN}" ]; then
    echo "ERROR: GITHUBREPOTOKEN was substituted with an empty value."
    exit 1
fi

# Keep the token out of process arguments and .git/config. The temporary
# credential file is mode 0600 and is removed after checkout or on script exit.
GIT_CREDENTIAL_FILE=$(mktemp)
chmod 600 "${GIT_CREDENTIAL_FILE}"
printf 'https://x-access-token:%s@github.com\n' "${GITHUB_REPO_TOKEN}" > "${GIT_CREDENTIAL_FILE}"
unset GITHUB_REPO_TOKEN
GIT_CREDENTIAL_HELPER="store --file=${GIT_CREDENTIAL_FILE}"

git -c credential.helper="${GIT_CREDENTIAL_HELPER}" \
    clone https://github.com/axon-groundlight/edge-endpoint.git
cd edge-endpoint/
# The launching script should update this to a specific commit.
SPECIFIC_COMMIT="__EE_COMMIT_HASH__"
if [ -n "$SPECIFIC_COMMIT" ]; then
    # See if the string got substituted.  Note can't compare to the whole thing
    # because that would be substituted too!
    if [ "${SPECIFIC_COMMIT:0:11}" != "__EE_COMMIT" ]; then
        echo "Checking out commit ${SPECIFIC_COMMIT}"
        # This is probably a merge commit, so we need to fetch it deliberately.
        git -c credential.helper="${GIT_CREDENTIAL_HELPER}" fetch origin "${SPECIFIC_COMMIT}"
        git checkout "${SPECIFIC_COMMIT}"
        rm -f "${GIT_CREDENTIAL_FILE}"
        GIT_CREDENTIAL_FILE=""
        EE_IMAGE_TAG="__EEIMAGETAG__"
        if [ "${EE_IMAGE_TAG:0:12}" != "__EEIMAGETAG" ]; then
            echo "Using image tag ${EE_IMAGE_TAG}"
        else
            echo "ERROR: EEIMAGETAG was not substituted.  Required for specific commit."
            exit 1
        fi
    else
        echo "It appears the commit hash was not substituted.  Staying on main."
        EE_IMAGE_TAG="release"
    fi
else
    echo "A blank commit hash was provided.  Staying on main."
    EE_IMAGE_TAG="release"
fi

# Set up k3s with GPU support
./deploy/bin/install-k3s.sh gpu

# Set up some shell niceties
TARGET_USER="ubuntu"
echo "alias k='kubectl'" >> /home/${TARGET_USER}/.bashrc
echo "source <(kubectl completion bash)" >> /home/${TARGET_USER}/.bashrc
echo "complete -F __start_kubectl k" >> /home/${TARGET_USER}/.bashrc
echo "set -o vi" >> /home/${TARGET_USER}/.bashrc
echo "export KUBECONFIG=/etc/rancher/k3s/k3s.yaml" >> /home/${TARGET_USER}/.bashrc
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml

# This should get substituted by the launching script
export GROUNDLIGHT_API_TOKEN="__GROUNDLIGHTAPITOKEN__"

# Install the edge-endpoint using helm.
# Override edgeEndpointTag (this PR's freshly-built image) but leave inferenceTag
# unset so it falls back to imageTag's default ("release") — the gl-edge-inference
# image is built on a different release cycle and `${EE_IMAGE_TAG}` never exists for it.
make helm-install HELM_ARGS="--set groundlightApiToken=${GROUNDLIGHT_API_TOKEN} --set edgeEndpointTag=${EE_IMAGE_TAG}"

# Configure kubectl to use the namespace where the EE is installed
kubectl config set-context edge --namespace=edge --cluster=default --user=default
kubectl config use-context edge

# Indicate that setup is complete
SETUP_COMPLETE=1
echo "EE is installed into kubernetes, which will attempt to finish the setup."