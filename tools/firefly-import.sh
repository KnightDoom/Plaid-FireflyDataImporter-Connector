#!/bin/sh
# Run in the Firefly III Data Importer container.
BASE_DIR=$IMPORT_DIR_ALLOWLIST
ARTISAN=$FIREFLY_IMPORTER_ARTISAN
IMPORTER_URL=$FIREFLY_IMPORTER_URL
[ -n "$ARTISAN" ] || ARTISAN=/var/www/html/artisan
[ -n "$IMPORTER_URL" ] || IMPORTER_URL=http://fireflydi:8080

if [ -z "$BASE_DIR" ] || [ ! -d "$BASE_DIR" ]; then
    echo "Set IMPORT_DIR_ALLOWLIST to the mounted export directory." >&2
    exit 1
fi
if [ ! -f "$ARTISAN" ] || ! command -v php >/dev/null 2>&1; then
    echo "Run this in the Data Importer container. Expected Artisan at $ARTISAN." >&2
    exit 1
fi

umask 077
report_date=$(date -u +%Y-%m-%d)
failed=0

echo "Looking in folder $BASE_DIR"
# Look in each bank folder and its account folders.
for folder in "$BASE_DIR"/* "$BASE_DIR"/*/account_*; do
    [ -d "$folder" ] || continue
    echo "Found folder $folder"

    for csv_file in "$folder"/*.[cC][sS][vV]; do
        [ -f "$csv_file" ] || continue
        stem=$(basename "$csv_file" | sed 's/\.[cC][sS][vV]$//')
        config="$folder/$stem.json"
        fallback="$folder/_fallback.json"
        report="$folder/$report_date-import.report.txt"

        if [ ! -f "$config" ]; then
            config=$fallback
        fi
        if [ ! -f "$config" ]; then
            echo "Waiting for matching JSON or _fallback.json: $csv_file"
            continue
        fi
        if [ -e "$csv_file.completed" ] || [ -L "$csv_file.completed" ]; then
            echo "Completed CSV already exists: $csv_file.completed" >&2
            failed=1
            continue
        fi
        if [ "$config" != "$fallback" ] && { [ -e "$config.completed" ] || [ -L "$config.completed" ]; }; then
            echo "Completed JSON already exists: $config.completed" >&2
            failed=1
            continue
        fi

        echo "Importing $csv_file with $config"
        if php "$ARTISAN" importer:import "$config" "$csv_file" >> "$report" 2>&1; then
            if mv "$csv_file" "$csv_file.completed" &&
               { [ "$config" = "$fallback" ] || mv "$config" "$config.completed"; }; then
                echo "Import completed. Report: $report"
            else
                echo "Import succeeded but archiving failed: $csv_file" >&2
                failed=1
            fi
        else
            echo "Import failed (exit $?). Files kept. Report: $report" >&2
            failed=1
        fi
    done

    if [ -f "$folder/simplefin.json" ]; then
        echo "Found simplefin.json in $folder"
        report="$folder/$report_date-simplefin-import.report.txt"
        if [ -z "$AUTO_IMPORT_SECRET" ] || [ -z "$FIREFLY_III_ACCESS_TOKEN" ]; then
            echo "SimpleFin needs AUTO_IMPORT_SECRET and FIREFLY_III_ACCESS_TOKEN." >&2
            failed=1
            continue
        fi
        if (
            cd "$folder" &&
            curl --silent --show-error --fail-with-body \
                --header 'Accept: application/json' \
                --header "Authorization: Bearer $FIREFLY_III_ACCESS_TOKEN" \
                --form-string "secret=$AUTO_IMPORT_SECRET" \
                --form 'json=@simplefin.json' \
                "$IMPORTER_URL/autoupload"
        ) >> "$report" 2>&1; then
            echo "SimpleFin request sent. Report: $report"
        else
            echo "SimpleFin request failed. Report: $report" >&2
            failed=1
        fi
    fi
done
exit "$failed"
