import logging
import os
import re

UUID_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

logger = logging.getLogger(__name__)


def delete_file(file_name):
    try:
        os.remove(file_name)
        logger.info(f"File '{file_name}' deleted successfully.")
    except OSError as e:
        logger.info(f"Error deleting file '{file_name}': {e}")


def get_dataset_dict(input_source: list[dict]) -> dict[str, dict]:
    cxg_dataset_dict = {}
    for config in input_source:
        matrix_id = get_dataset_id_from_link(config["CxG_link"])
        cxg_dataset_dict[matrix_id] = {
            "author_cell_type_list": config["author_cell_type_list"],
            "download_url": config["download_url"],
            "dataset_id": config.get("dataset_id"),
            "dataset_version_id": config.get("dataset_version_id"),
        }
    return cxg_dataset_dict


def get_dataset_id_from_link(link: str) -> str:
    """Return the dataset UUID embedded in a CxG explorer link or an h5ad download URL.

    Examples:
        https://cellxgene.cziscience.com/e/<uuid>.cxg/  -> <uuid>
        https://datasets.cellxgene.cziscience.com/<uuid>.h5ad -> <uuid>
    """
    match = UUID_PATTERN.search(link or "")
    if match is None:
        raise ValueError(f"No dataset UUID found in link: {link!r}")
    return match.group(0)
