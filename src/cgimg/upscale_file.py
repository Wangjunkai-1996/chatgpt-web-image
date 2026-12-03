"""Local super-resolution of a static image to a new PNG file."""
from pathlib import Path

from PIL import Image, ImageOps

from cgimg import super_resolution


def upscale_file(source: Path, destination: Path) -> None:
    if destination.suffix.lower() != ".png":
        raise ValueError("choose a .png output file for super-resolution")
    with Image.open(source) as image:
        if image.format == "GIF" or getattr(image, "n_frames", 1) > 1:
            raise ValueError("super-resolution supports static, non-GIF images only")
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Reserve exclusively so an existing input or output cannot be overwritten.
        output = destination.open("xb")
        try:
            with output:
                with ImageOps.exif_transpose(image) as oriented:
                    with super_resolution.upscale_image(oriented) as enlarged:
                        enlarged.save(output, format="PNG")
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
