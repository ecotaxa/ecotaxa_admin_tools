from pathlib import Path

from openapi_python_client import MetaType, generate
from openapi_python_client.config import Config, ConfigFile


def generate_client() -> None:
    config_file = ConfigFile(
        package_name_override="ecotaxa_client",
        use_path_prefixes_for_title_model_names=True,
    )
    document_source = "https://ecotaxa.obs-vlfr.fr/api/openapi.json"
    # document_source = Path("../../ecotaxa_back/openapi.json") # Uncomment for local dev
    config = Config.from_sources(
        config_file=config_file,
        meta_type=MetaType.NONE,  # Options: MetaType.POETRY, MetaType.SETUP, MetaType.PDM, MetaType.UV, MetaType.NONE
        document_source=document_source,
        file_encoding="utf-8",
        overwrite=True,
        output_path=None,
    )

    errors = generate(config=config)

    if errors:
        print("Problems during generation :")
        for err in errors:
            print(f"- {err.header} : {err.detail}")
    else:
        print(
            f"Client generated successfully in {config.output_path or config.project_name_override}"
        )


if __name__ == "__main__":
    generate_client()
