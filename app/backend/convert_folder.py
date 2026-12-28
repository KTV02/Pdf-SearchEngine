import tempfile
import time
import psutil  # To monitor system resources
from pypdf import PdfReader, PdfWriter
from indexing import extract_page_text, has_searchable_text
from pdf2image import convert_from_path
from pytesseract import image_to_pdf_or_hocr, pytesseract, Output
from io import BytesIO
from PIL import Image
import logging
import subprocess
import os
import shutil
import traceback

# Set up logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler('convert_folder.log', mode='a')
    ]
)
logger = logging.getLogger(__name__)

# Path to Tesseract
pytesseract.tesseract_cmd = '/usr/bin/tesseract'
poppler_path = '/usr/bin/'  # Adjust for your Raspberry Pi environment

# Tesseract loads the German and the English model together and picks the better
# match for every word, so German, English and mixed documents need no setting.
# Both language packs are installed in the backend image.
OCR_LANGUAGES = "deu+eng"

# Define thresholds for resource usage (adjust as needed for your Pi)
CPU_THRESHOLD = 75  # Max CPU usage percentage
CPU_WAIT_SECONDS = 20  # A busy CPU delays each page by this time at most.
MEMORY_THRESHOLD = 95  # Max memory usage percentage
MEMORY_WAIT_SECONDS = 1800  # The OCR gives up if there is too little memory for this long.
OCR_NICE = 10  # The OCR leaves the CPU to other programs first.

def wait_for_resources(should_pause=None):
    """
    Let other programs go first before the OCR of a page. A busy CPU only makes the
    OCR slower, so it does not stop it. Too little memory could stop the whole computer.
    """
    started = time.monotonic()
    while True:
        cpu_usage = psutil.cpu_percent(interval=1)
        memory_usage = psutil.virtual_memory().percent
        waited = time.monotonic() - started

        if memory_usage < MEMORY_THRESHOLD:
            if cpu_usage < CPU_THRESHOLD or waited >= CPU_WAIT_SECONDS:
                return
        elif waited >= MEMORY_WAIT_SECONDS:
            logger.error("Aborted because of ressource constraints")
            raise Exception("System has too little free memory for OCR")
        logger.info(f"High resource usage detected: CPU {cpu_usage}%, Memory {memory_usage}%. Waiting...")
        if should_pause:
            should_pause()
        time.sleep(5)  # Wait before rechecking

def correct_image_orientation(image):
    """
    Corrects the orientation of an image using Tesseract's orientation detection.

    Args:
        image (PIL.Image.Image): The image to analyze and correct.

    Returns:
        PIL.Image.Image: The corrected image.
    """
    try:
        # Detect orientation
        data = pytesseract.image_to_osd(image, output_type=Output.DICT)
        rotation = int(data.get("rotate", 0))

        if rotation != 0:
            # Rotate image to correct orientation
            logger.info(f"Correcting image orientation by {rotation} degrees.")
            return image.rotate(-rotation, expand=True)
        return image
    except Exception as e:
        logger.error(f"Error detecting orientation: {e}", exc_info=True)
        return image  # Return the original image if detection fails


def get_pdf_page_count(pdf_path):
    """
    Get the number of pages using pdfinfo (poppler-utils).
    Ultra-low memory usage.
    """
    try:
        result = subprocess.run(
            ["pdfinfo", pdf_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True
        )
        for line in result.stdout.split('\n'):
            if line.startswith('Pages:'):
                return int(line.split(':')[1].strip())
    except Exception as e:
        logger.error(f"Failed to count pages with pdfinfo: {e}")
        raise


def recognize_page(input_pdf_path, page_number, text_only=False, *, max_pixels=None):
    """
    OCR one page. Returns it as a PDF, or None if the page gives no image.
    With `text_only` the PDF has the invisible text layer, but not the image.
    """
    page = {"first_page": page_number, "last_page": page_number, "poppler_path": poppler_path}
    if max_pixels:
        page["size"] = max_pixels
    try:
        images = convert_from_path(input_pdf_path, dpi=200, **page)
    except Exception as e:
        logger.warning("Default DPI failed for page {}: {}".format(page_number, e))
        logger.info(f"Retrying with lower DPI for page {page_number}...")
        images = convert_from_path(input_pdf_path, dpi=100, **page)

    if not images:
        return None
    if images[0].convert("L").getextrema() == (255, 255):
        return None  # A completely white page has no text to recognize.
    if len(images) > 1:
        logger.error("multiple images found")
    return image_to_pdf_or_hocr(
        correct_image_orientation(images[0]), extension="pdf", lang=OCR_LANGUAGES, nice=OCR_NICE,
        config="-c textonly_pdf=1" if text_only else "",
    )


def read_finished_page(path):
    """A page from an earlier run that did not finish the document, or None."""
    try:
        with open(path, "rb") as source:
            return PdfReader(BytesIO(source.read())).pages[0]
    except FileNotFoundError:
        return None
    except Exception as e:
        logger.warning(f"The saved page {path} is not readable, so it is recognized again: {e}")
        return None


def save_finished_page(path, pdf_bytes):
    """This only saves work later, so the OCR goes on if it is not possible."""
    temp_path = None
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        handle, temp_path = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".part")
        with os.fdopen(handle, "wb") as output:
            output.write(pdf_bytes)
        os.replace(temp_path, path)
    except OSError as e:
        logger.warning(f"The finished page {path} could not be saved: {e}")
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


def page_render_limit(page):
    """Bound oversized scan canvases while retaining the usual DPI on normal pages."""
    longest_side = max(abs(page.mediabox.width), abs(page.mediabox.height))
    return 3200 if longest_side * 200 / 72 > 3200 else None


def page_has_searchable_text(page):
    try:
        return has_searchable_text(extract_page_text(page))
    except Exception:
        logger.warning("Unable to extract the page's text layer. Trying OCR.", exc_info=True)
        return False


def recognize_missing_page_text(path, page, number, should_pause, pages_dir):
    """Recover text for an index page without rewriting the source PDF."""
    if should_pause:
        should_pause()
    try:
        native = extract_page_text(page)
    except Exception:
        native = ""
    if has_searchable_text(native):
        return native
    cache_path = os.path.join(pages_dir, f"{number}.pdf")
    saved = read_finished_page(cache_path)
    if saved is not None:
        return extract_page_text(saved)

    wait_for_resources(should_pause)
    limit = page_render_limit(page)
    options = {"max_pixels": limit} if limit else {}
    pdf_bytes = recognize_page(path, number, text_only=True, **options)
    if not pdf_bytes:
        return ""
    text = extract_page_text(PdfReader(BytesIO(pdf_bytes)).pages[0])
    save_finished_page(cache_path, pdf_bytes)
    return text


def convert_pdf_to_searchable(input_pdf_path, output_pdf_path, should_pause=None, pages_dir=None, text_only=False):
    """
    Apply OCR to a PDF step-by-step to ensure stability and low resource usage,
    with added orientation correction.

    `pages_dir` keeps each finished page. If the OCR is interrupted, the next call with
    the same folder continues there. The caller deletes it when the document is done.
    Pages with extractable text are copied as they are. With `text_only` the
    newly recognized pages contain just the OCR text layer.
    """
    logger.info(f"Starting OCR for: {input_pdf_path}")
    source = None

    try:

        # Read the input PDF to get the total number of pages
        pdfinfopages=get_pdf_page_count(input_pdf_path)
        logger.info(f"According to pdfinfo this has '{pdfinfopages}' pages")
        # With the path, pypdf would keep the whole file in memory until the OCR is done.
        source = open(input_pdf_path, "rb")
        reader = PdfReader(source)

        # Handle encrypted PDFs
        if reader.is_encrypted:
            try:
                reader.decrypt("")  # Attempt to decrypt with an empty password
                logger.info(f"PDF '{input_pdf_path}' was successfully decrypted.")
            except Exception as e:
                logger.error(f"Failed to decrypt PDF '{input_pdf_path}': {e}")
                return  # Skip processing if decryption fails

        writer = PdfWriter()
        num_pages = len(reader.pages)
        logger.info(f"Pdf has '{num_pages}' pages")

        # Process the PDF page-by-page
        for page_number in range(1, num_pages + 1):
            if should_pause:
                should_pause()
            original = reader.pages[page_number - 1]
            if page_has_searchable_text(original):
                writer.add_page(original)
                continue
            page_path = os.path.join(pages_dir, f"{page_number}.pdf") if pages_dir else None
            finished_page = read_finished_page(page_path) if page_path else None
            if finished_page is not None:
                writer.add_page(finished_page if has_searchable_text(extract_page_text(finished_page)) else original)
                continue
            logger.info(f"Processing page {page_number} of {num_pages} for {input_pdf_path}")

            # Wait for resources to be available
            wait_for_resources(should_pause)

            try:
                limit = page_render_limit(original)
                render_options = {"max_pixels": limit} if limit else {}
                pdf_bytes = recognize_page(input_pdf_path, page_number, text_only, **render_options)
                if pdf_bytes is None:
                    logger.warning(f"No images returned for page {page_number}. Skipping...")
                    writer.add_page(original)
                    continue
                recognized = PdfReader(BytesIO(pdf_bytes)).pages[0]
                # A drawing or photo without text keeps its original quality.
                writer.add_page(recognized if has_searchable_text(extract_page_text(recognized)) else original)
                if page_path:
                    save_finished_page(page_path, pdf_bytes)
                logger.info(f"OCR completed for page {page_number}.")
            except Exception as page_error:
                if getattr(page_error, "coordinator_pause_requested", False):
                    raise
                logger.error(f"Error processing page {page_number}: {page_error}", exc_info=True)
                # The result can replace the uploaded file, so keep the page without text.
                writer.add_page(original)

        # Once at the end: after every page, a long scan would write many gigabytes.
        if len(writer.pages):
            with open(output_pdf_path, "wb") as f_out:
                writer.write(f_out)
        logger.info(f"OCR completed successfully for: {input_pdf_path}")

    except Exception as e:
        if getattr(e, "coordinator_pause_requested", False):
            raise
        logger.error(f"Error in convert_pdf_to_searchable for {input_pdf_path}: {e}", exc_info=True)
        raise
    finally:
        if source:
            source.close()





def process_folder(input_folder, output_root):
    """
    Recursively processes a folder, converting all PDFs to searchable PDFs
    and replicating the folder structure under a new root.

    Args:
        input_folder (str): Path to the folder to scan.
        output_root (str): Root path of the converted folder structure.
    """
    logger.info(f"Starting to process folder: {input_folder}")
    try:
        for root, dirs, files in os.walk(input_folder):
            # Determine corresponding output folder path
            relative_path = os.path.relpath(root, input_folder)
            output_folder = os.path.join(output_root, relative_path)

            # Ensure the output folder exists
            os.makedirs(output_folder, exist_ok=True)

            for file in files:
                input_file_path = os.path.join(root, file)
                output_file_path = os.path.join(output_folder, file)

                if file.lower().endswith(".pdf"):
                    logger.info(f"Converting: {input_file_path} -> {output_file_path}")
                    # Convert PDF to searchable PDF
                    try:
                        convert_pdf_to_searchable(input_file_path, output_file_path)
                    except Exception as e:
                        logger.error(f"Error converting {input_file_path}: {e}")
                        traceback.print_exc()  # Print traceback for debugging
                else:
                    # Copy non-PDF files directly
                    logger.info(f"Copying non-PDF file: {input_file_path} -> {output_file_path}")
                    shutil.copy2(input_file_path, output_file_path)

        logger.info(f"Processing completed. Converted folder: {output_root}")

    except Exception as e:
        logger.error(f"Error processing folder {input_folder}: {e}")
        traceback.print_exc()  # Print traceback for debugging
        raise  # Re-raise the exception to let the caller know


# Example for testing the function directly
# convert_pdf_to_searchable("test.pdf", "ocr_test.pdf")
# process_folder("input_folder", "output_folder")



#convert_pdf_to_searchable("test.pdf", "ocr.pdf")
##if __name__ == "__main__":
##    input_folder = input("Enter the path to the input folder: ").strip()
##
##    # Define the output folder (renamed root folder as 'converted')
##    output_root = os.path.join(os.path.dirname(input_folder), "converted")
##
##    if not os.path.exists(input_folder):
##        print(f"Error: Input folder '{input_folder}' does not exist.")
##    else:
##        process_folder(input_folder, output_root)
##
