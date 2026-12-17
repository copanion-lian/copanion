# Auto Research example: Rotation-VQ

**From a research question to an implemented method, experiments, and a paper.**

This example presents the Rotation-VQ study from the
[Copanion paper](https://arxiv.org/abs/2612.04936). Copanion investigated how to
train vector-quantized image models more effectively, developed **Coupled Gradient
Alignment with Delayed Rotation (CGA)**, and wrote a complete research manuscript.

[Read the generated paper](paper.pdf)

## The generated paper

**Coupled Gradient Alignment with Delayed Rotation for Hard Vector Quantization**

The 14-page manuscript includes a literature review, the proposed method,
experiments on CIFAR-10 and CIFAR-100, supporting analyses, and appendices with
implementation details and seed-level results.

<p align="center">
  <a href="paper.pdf">
    <img src="assets/paper-preview.png" alt="First page of the Copanion-generated Rotation-VQ manuscript, titled Coupled Gradient Alignment with Delayed Rotation for Hard Vector Quantization" width="440">
  </a>
</p>

## The research question

A vector-quantized autoencoder represents an image using entries from a learned
codebook. Selecting the nearest code is a discrete operation, so training needs
a substitute gradient to update the encoder. Poor coordination between the
encoder and the codebook can lead to reconstruction errors and underused codes.

The research objective was to improve gradient propagation through this discrete
bottleneck, increasing codebook utilization while reducing quantization and image
reconstruction errors.

## What Copanion developed

CGA keeps hard nearest-neighbor quantization in the forward pass and coordinates
two parts of training:

- **Stabilize the codebook.** Lightweight code-side correction and synchronization
  help align encoder representations with the codes they select; an entropy
  balance term encourages broader code usage.
- **Delay the rotation gradient.** Geometry-aware backward updates start after
  the initial assignments have begun to stabilize. In the selected configuration,
  code-side stabilization starts at epoch 8 and rotation starts at epoch 9.

The manuscript compares this method with straight-through training (STE),
VQ-Torch-style alignment, immediate rotation, and SimpleVQ, then examines nearby
variants and their trade-offs.

## Experimental results

The following results are two-seed test means under a matched CIFAR tokenizer
protocol. All methods use the same backbone, data split, training budget, and
checkpoint-selection rule.

| Method | CIFAR-10 PSNR ↑ | CIFAR-10 LPIPS ↓ | CIFAR-100 PSNR ↑ | CIFAR-100 LPIPS ↓ |
| --- | ---: | ---: | ---: | ---: |
| STE | 24.06 | 0.200 | 23.99 | 0.190 |
| VQ-Torch-style alignment | 24.57 | 0.174 | 24.42 | 0.168 |
| Rotation Trick | 21.52 | 0.222 | 21.60 | 0.218 |
| SimpleVQ | 24.05 | 0.172 | 23.83 | 0.171 |
| **CGA (Copanion)** | **28.06** | **0.070** | **28.10** | **0.062** |

PSNR is measured in dB; higher is better. Lower LPIPS indicates better perceptual
reconstruction. CGA improves PSNR over the VQ-Torch-style baseline by **3.49 dB**
on CIFAR-10 and **3.68 dB** on CIFAR-100. Quantization residual, code usage, and
normalized perplexity are also reported in the [full manuscript](paper.pdf).

<details>
<summary><strong>Evaluation settings</strong></summary>

| Component | Setting |
| --- | --- |
| Task | Image reconstruction with hard vector quantization |
| Data | [CIFAR-10 and CIFAR-100](https://www.cs.toronto.edu/~kriz/cifar.html) |
| Split | Fixed 45,000 / 5,000 train-validation split from each official training set; all 10,000 test images |
| Backbone | Shared autoencoder with hidden and latent width 128; 512 codebook entries |
| Training | AdamW; learning rate 0.0002; weight decay 0.0001; batch size 128; 30 epochs |
| Model selection | Lowest validation LPIPS, evaluated every 5 epochs |
| Seeds | 123 and 321 |
| Metrics | PSNR, LPIPS-Alex, quantization residual, code-usage fraction, normalized perplexity |

The VQ-Torch-style comparator is implemented within the common evaluation codebase.

</details>
