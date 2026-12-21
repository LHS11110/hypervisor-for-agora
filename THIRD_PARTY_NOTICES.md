# Third-party notices and binary distribution review

This repository's own scripts/workers are Apache-2.0 licensed. They download/install separate third-party binaries; the project LICENSE does not relicense those binaries.

| Component | Review basis |
| --- | --- |
| Cloud Hypervisor v54.0 and ch-remote | Upstream Apache-2.0/BSD-3-Clause terms; preserve the selected license and upstream notices. Binary Rust dependencies may add their own notices. |
| edk2 CLOUDHV firmware ch-97eeb7b09 | edk2 BSD-2-Clause-Patent and component-specific terms; inspect that firmware build's complete license inventory. |
| Ubuntu 24.04 guest image/kernel | Ubuntu contains many licenses; Linux GPL-2.0 and other component obligations apply when conveying images. A download checksum/GPG signature is not a source/license bundle. |
| Clang/LLVM runtime and JIT worker libraries | Apache-2.0 WITH LLVM-exception and each linked library's terms. |
| GCC/OpenJDK, rustc, Cargo, Python, Node, Bash and installed packages | Each runtime/library retains its own license, including relevant GPL/classpath/runtime exceptions. Keep guest package copyright files. |
| Automerge 3.5.0 (`@automerge/automerge`) | MIT. Bundled into `runtime/guest/workspace-crdt.cjs` by `runtime/workspace/build.mjs`; the bundle header carries the full upstream LICENSE text. esbuild is a build-time tool only and is not shipped. |
| Lean 4 toolchain (`leanprovercommunity/lean4` stage) | Apache-2.0. Copied into the guest at `/opt/agora/proof/lean`; keep the toolchain's LICENSE files when conveying the image. |
| Rocq Prover 9.1.1 (`rocq/rocq-prover` stage, OCaml/opam switch) | Rocq is LGPL-2.1-only; OCaml and opam packages carry their own (mostly LGPL-2.1 with linking exception) terms. Copied into the guest at `/opt/agora/proof/rocq`; when conveying the image, keep the license files and provide or offer the corresponding source. |
| Python, Node.js and Eclipse Temurin base images used as build stages | Python PSF-2.0, Node.js MIT (plus bundled dependency notices), Temurin GPL-2.0 with Classpath Exception. Runtimes copied into the guest keep their license directories. |
| Maven/pip/npm/Cargo packages installed by users | Per-package licenses vary and are not covered by this repository's license. |

Downloaded firmware, guest disks, caches, binaries and snapshots are excluded by `.gitignore`. The Git source does not ship them. Before distributing a VM image, executable or appliance, create an exact package/binary inventory, preserve LICENSE/NOTICE files and provide corresponding source or a valid source offer where required. This audit does not establish compliance of a future combined VM image.

Sources: [Cloud Hypervisor contribution/license policy](https://github.com/cloud-hypervisor/cloud-hypervisor/blob/main/CONTRIBUTING.md), [edk2 license](https://github.com/tianocore/edk2/blob/master/License.txt), [GNU license FAQ](https://www.gnu.org/licenses/gpl-faq.html).

The optional Jupyter notebook environment includes jupyter-client 8.6.3, ipykernel 6.30.1 (BSD-3-Clause), matplotlib 3.10.7 (Matplotlib/BSD-compatible license), pandas 2.3.3 (BSD-3-Clause), and their Python dependencies. Their installed `.dist-info` license files remain in the guest/package bundle. Notebook HTML rendering uses the browser sandbox and does not bundle JupyterLab. The deployment bundle is under `/usr/local/lib/agora-hypervisor/guest/notebook-py312`; it is not tracked by Git. Package licenses do not change this repository's own license.
