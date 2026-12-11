# The image every training job runs in. CUDA, PyTorch and the usual
# vision-language libraries are already installed, so jobs start in seconds.
# A job can add more with a requirements.txt next to its entry script.
FROM pytorch/pytorch:2.7.1-cuda12.6-cudnn9-runtime

RUN pip install --no-cache-dir \
      "transformers>=4.51,<5" "peft>=0.15" "accelerate>=1.6" "datasets>=3" \
      "bitsandbytes>=0.45" "huggingface_hub>=0.30" "safetensors" "pillow" \
      "num2words" "scikit-learn" "pandas" "matplotlib"

COPY sdk /tmp/sdk
RUN pip install --no-cache-dir /tmp/sdk && rm -rf /tmp/sdk

ENV HF_HOME=/cache/hf PIP_CACHE_DIR=/cache/pip PYTHONUNBUFFERED=1
WORKDIR /workspace
