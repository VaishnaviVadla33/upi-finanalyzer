"""Draw a made-up receipt, so Gemini can be tested without sending anyone's real payment.

Usage: python tests/make_sample_receipt.py [output.png]
"""
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

DEFAULT = Path(__file__).resolve().parent.parent / "samples" / "made_up_receipt.png"
FONT = next((path for path in (
    "C:/Windows/Fonts/Nirmala.ttc", "C:/Windows/Fonts/Nirmala.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
) if Path(path).exists()), None)

# text, height on the page, size. The centred layout is unlike the ones the local rules know.
LINES = [
    ("SAMPLE - NOT A REAL PAYMENT", 90, 34),
    ("To Asha Test Stores", 330, 48),
    ("₹1,275.50", 450, 110),
    ("Completed", 640, 40),
    ("14 Mar 2025, 6:42 pm", 730, 40),
    ("From: Ravi Example (Test Bank 0000)", 930, 36),
    ("UPI transaction ID: 000000000000", 1010, 36),
]


def draw(path):
    image = Image.new("RGB", (1080, 1500), "white")
    canvas = ImageDraw.Draw(image)
    for text, top, size in LINES:
        font = ImageFont.truetype(FONT, size) if FONT else ImageFont.load_default(size)
        canvas.text((540, top), text, font=font, fill="black", anchor="ma")
    image.save(path)


if __name__ == "__main__":
    output = sys.argv[1] if len(sys.argv) > 1 else DEFAULT
    draw(output)
    print(f"Saved {output}")
