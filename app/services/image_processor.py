"""
Image Processor Service

Provides image compression and processing functionality.
Resizes images to FHD (1920x1080) resolution and optimizes file size.
"""

import io
import logging
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

# FHD resolution
FHD_WIDTH = 1920
FHD_HEIGHT = 1080

# Supported image types
SUPPORTED_IMAGE_TYPES = {
    'image/png': '.png',
    'image/jpeg': '.jpg',
    'image/jpg': '.jpg',
    'image/gif': '.gif',
    'image/webp': '.webp',
}

# Types that support transparency
TRANSPARENCY_TYPES = {'image/png', 'image/gif', 'image/webp'}

# JPEG compression quality
JPEG_QUALITY = 85


def is_supported_image(content_type: str) -> bool:
    """
    Check if the given content type is a supported image type.

    Args:
        content_type: MIME type

    Returns:
        Whether the type is supported
    """
    return content_type.lower() in SUPPORTED_IMAGE_TYPES


def get_image_extension(content_type: str) -> str:
    """
    Return the file extension for the given MIME type.

    Args:
        content_type: MIME type

    Returns:
        File extension (e.g., '.png')
    """
    return SUPPORTED_IMAGE_TYPES.get(content_type.lower(), '.jpg')


def compress_image_to_fhd(
    image_data: bytes,
    content_type: str,
    max_width: int = FHD_WIDTH,
    max_height: int = FHD_HEIGHT
) -> Tuple[bytes, str, int, int, bool]:
    """
    Resize and compress an image to FHD or below.

    Args:
        image_data: Original image binary data
        content_type: Original MIME type
        max_width: Maximum width (default: 1920)
        max_height: Maximum height (default: 1080)

    Returns:
        Tuple of (compressed image binary, new content_type, width, height, was_compressed)
    """
    try:
        from PIL import Image

        # Open the image
        img = Image.open(io.BytesIO(image_data))
        original_width, original_height = img.size
        is_compressed = False

        # Check for transparency
        has_transparency = (
            img.mode in ('RGBA', 'LA', 'P') and
            content_type.lower() in TRANSPARENCY_TYPES
        )

        # Only resize if larger than FHD
        if original_width > max_width or original_height > max_height:
            # Resize while maintaining aspect ratio
            ratio = min(max_width / original_width, max_height / original_height)
            new_width = int(original_width * ratio)
            new_height = int(original_height * ratio)

            # LANCZOS resampling (high quality)
            img = img.resize((new_width, new_height), Image.Resampling.LANCZOS)
            is_compressed = True
            logger.info(
                f"Image resized: {original_width}x{original_height} -> {new_width}x{new_height}"
            )
        else:
            new_width, new_height = original_width, original_height

        # Determine output format
        output_buffer = io.BytesIO()

        if has_transparency:
            # Keep as PNG if image has transparency
            if img.mode != 'RGBA':
                img = img.convert('RGBA')
            img.save(output_buffer, format='PNG', optimize=True)
            new_content_type = 'image/png'
        else:
            # Convert to JPEG if no transparency (saves space)
            if img.mode in ('RGBA', 'P'):
                img = img.convert('RGB')
            img.save(output_buffer, format='JPEG', quality=JPEG_QUALITY, optimize=True)
            new_content_type = 'image/jpeg'
            if content_type.lower() not in ('image/jpeg', 'image/jpg'):
                is_compressed = True

        output_buffer.seek(0)
        compressed_data = output_buffer.read()

        # Keep original if compressed size is larger (for small images)
        if len(compressed_data) > len(image_data) and not is_compressed:
            return image_data, content_type, new_width, new_height, False

        logger.info(
            f"Image processed: {len(image_data)} -> {len(compressed_data)} bytes, "
            f"type: {content_type} -> {new_content_type}"
        )

        return compressed_data, new_content_type, new_width, new_height, is_compressed

    except ImportError:
        logger.error("Pillow is not installed. Image compression disabled.")
        return image_data, content_type, 0, 0, False
    except Exception as e:
        logger.error(f"Image compression failed: {e}")
        return image_data, content_type, 0, 0, False


def get_image_dimensions(image_data: bytes) -> Tuple[int, int]:
    """
    Return the dimensions of an image.

    Args:
        image_data: Image binary data

    Returns:
        (width, height) tuple, or (0, 0) on failure
    """
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(image_data))
        return img.size
    except Exception as e:
        logger.error(f"Failed to get image dimensions: {e}")
        return 0, 0
