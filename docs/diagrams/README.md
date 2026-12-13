# Diagrams

Each diagram is an [Excalidraw](https://excalidraw.com) file (`.excalidraw`, the source) with the PNG the docs show beside it.

| Diagram | Shows | Shown in |
| --- | --- | --- |
| [site-networks](site-networks.png) | A bare Proxmox VE site's networks and the addresses the config gives them | [PLAN.md](../PLAN.md#3-what-the-site-provides) |
| [day0-run](day0-run.png) | The three Day 0 commands, what `dciab up` runs, and where Cluster API lives | [README.md](../../README.md#the-run-at-a-glance) |
| [design-choices](design-choices.png) | What to decide first, and the config key that holds each choice | [PLAN.md](../PLAN.md) |
| [trust-and-secrets](trust-and-secrets.png) | The release key, the recipients, the platform CA, and where each kind of secret lives | [PLAN.md](../PLAN.md#4-recipients-and-their-keys) |

To change one, open its `.excalidraw` file at excalidraw.com (or in the VS Code Excalidraw extension), edit, save it back here, then render the PNG:

```console
$ python3 hack/render_diagrams.py
```

It needs npm, Python's playwright and PyYAML packages (Pillow too, for smaller PNGs), and Chrome or Chromium. Text is drawn with the machine's sans-serif font, so a re-render elsewhere can shift slightly. `tests/test_diagrams.py` fails while a PNG doesn't match its current source (it compares the source's sha256, which the PNG records).

Keep a diagram readable at the docs' width: about 1,250 units wide, text 16 or larger, and few words. The page around it explains; the diagram shows how the parts relate.
