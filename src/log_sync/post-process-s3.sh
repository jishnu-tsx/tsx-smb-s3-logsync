#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
CONFIG_PATH=""
ENV_PATH=""
FILTER_TARGET=""
OVERRIDE_SOURCE_PREFIX=""
OVERRIDE_LIST_PREFIX=""
PENDING_FILE=""

die() { printf 'Error: %s\n' "$*" >&2; exit 1; }

while (( $# > 0 )); do
    case $1 in
        --config)
            (( $# >= 2 )) || die '--config requires a path'
            CONFIG_PATH=$2; shift 2 ;;
        --env-file)
            (( $# >= 2 )) || die '--env-file requires a path'
            ENV_PATH=$2; shift 2 ;;
        --target)
            (( $# >= 2 )) || die '--target requires a target name'
            FILTER_TARGET=$2; shift 2 ;;
        --source-prefix)
            (( $# >= 2 )) || die '--source-prefix requires a prefix'
            OVERRIDE_SOURCE_PREFIX=$2; shift 2 ;;
        --list-prefix)
            (( $# >= 2 )) || die '--list-prefix requires a prefix'
            OVERRIDE_LIST_PREFIX=$2; shift 2 ;;
        --pending-file)
            (( $# >= 2 )) || die '--pending-file requires a path'
            PENDING_FILE=$2; shift 2 ;;
        *)
            die "Unknown argument: $1" ;;
    esac
done

if [[ -z $CONFIG_PATH ]]; then
    if [[ -f "$SCRIPT_DIR/../../config/targets.yaml" ]]; then
        CONFIG_PATH="$SCRIPT_DIR/../../config/targets.yaml"
    else
        CONFIG_PATH="$SCRIPT_DIR/targets.example.yaml"
    fi
fi

for command in yq gzip mktemp date sort mkfifo; do
    command -v "$command" >/dev/null 2>&1 || die "Required command not found: $command"
done
[[ $(yq --version) == *'version v4.'* ]] || die 'Mike Farah yq version 4 is required'
DEST_TZ=${TIMEZONE:-UTC0}
export TZ=UTC0

component() {
    local value=$1 label=$2 upper=${1^^}
    [[ -n $value && $value != . && $value != .. && $value != *[\\/:\"\<\>\|\?\*]* &&
       $value != *' ' && $value != *. && ! $value =~ [[:cntrl:]] ]] ||
        die "$label must be a single valid path component: $value"
    upper=${upper%%.*}
    [[ ! $upper =~ ^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$ ]] ||
        die "$label is a reserved Windows name: $value"
}

get_string() {
    local query=".targets[$index].$1" tag
    tag=$(yq -r "$query | tag" "$CONFIG_PATH") || die "Cannot read $1"
    [[ $tag == '!!str' ]] || die "$name: $1 must be a string"
    FIELD=$(yq -r "$query" "$CONFIG_PATH") || die "Cannot read $1"
    [[ -n $FIELD ]] || die "$name: $1 must not be empty"
}

get_optional_string() {
    local query=".targets[$index].$1" tag
    tag=$(yq -r "$query | tag" "$CONFIG_PATH") || die "Cannot read $1"
    if [[ $tag == '!!null' ]]; then
        FIELD=""
        return 1
    fi
    [[ $tag == '!!str' ]] || die "$name: $1 must be a string or null"
    FIELD=$(yq -r "$query" "$CONFIG_PATH") || die "Cannot read $1"
    if [[ -z $FIELD ]]; then
        return 1
    fi
    return 0
}

prepare_date_format() {
    local format=$1 char directive i=0 group=0
    DATE_REGEX='^'
    YEAR_INDEX=0 MONTH_INDEX=0 DAY_INDEX=0 SHORT_YEAR=0
    while (( i < ${#format} )); do
        char=${format:i:1}
        if [[ $char == '%' ]]; then
            ((i+=1))
            (( i < ${#format} )) || die "Invalid date format: $format"
            directive=${format:i:1}
            ((group+=1))
            case $directive in
                Y) (( YEAR_INDEX == 0 )) || die "Repeated year in date format: $format"
                   YEAR_INDEX=$group; DATE_REGEX+='([0-9]{4})' ;;
                y) (( YEAR_INDEX == 0 )) || die "Repeated year in date format: $format"
                   YEAR_INDEX=$group; SHORT_YEAR=1; DATE_REGEX+='([0-9]{2})' ;;
                m) (( MONTH_INDEX == 0 )) || die "Repeated month in date format: $format"
                   MONTH_INDEX=$group; DATE_REGEX+='([0-9]{1,2})' ;;
                d) (( DAY_INDEX == 0 )) || die "Repeated day in date format: $format"
                   DAY_INDEX=$group; DATE_REGEX+='([0-9]{1,2})' ;;
                *) die "Bash supports only %Y, %y, %m and %d in date formats: $format" ;;
            esac
        else
            case $char in
                [\\.\^\$\*\+\?\(\)\[\]\{\}\|]) DATE_REGEX+="\\$char" ;;
                *) DATE_REGEX+=$char ;;
            esac
        fi
        ((i+=1))
    done
    DATE_REGEX+='$'
    (( YEAR_INDEX && MONTH_INDEX && DAY_INDEX )) || die "Date format needs year, month and day: $format"
}

parse_date() {
    local value=$1 year month day max
    [[ $value =~ $DATE_REGEX ]] || die "Cannot parse date '$value' using $date_format"
    year=$((10#${BASH_REMATCH[YEAR_INDEX]}))
    month=$((10#${BASH_REMATCH[MONTH_INDEX]}))
    day=$((10#${BASH_REMATCH[DAY_INDEX]}))
    if (( SHORT_YEAR )); then
        if (( year <= 68 )); then ((year+=2000)); else ((year+=1900)); fi
    fi
    (( year >= 1 && month >= 1 && month <= 12 && day >= 1 )) || die "Invalid date: $value"
    case $month in
        4|6|9|11) max=30 ;;
        2) max=28; if (( year % 4 == 0 && (year % 100 != 0 || year % 400 == 0) )); then max=29; fi ;;
        *) max=31 ;;
    esac
    (( day <= max )) || die "Invalid date: $value"
    printf -v PARSED_DATE '%04d-%02d-%02d' "$year" "$month" "$day"
}

normalize_prefix() {
    local val=$1
    val=${val//\\//}
    while [[ $val == /* ]]; do val=${val#/}; done
    while [[ $val == */ ]]; do val=${val%/}; done
    printf '%s' "$val"
}

strip_etag_quotes() {
    local val=$1
    val=${val#\"}
    val=${val%\"}
    printf '%s' "$val"
}

load_env_file() {
    local path=$1 line env_key env_value
    declare -A env_seen=()
    while IFS= read -r line || [[ -n $line ]]; do
        line=${line%$'\r'}
        [[ $line =~ ^[[:space:]]*(#|$) ]] && continue
        [[ $line =~ ^([A-Z][A-Z0-9_]*)=(.*)$ ]] || die "Invalid assignment in $path"
        env_key=${BASH_REMATCH[1]}
        env_value=${BASH_REMATCH[2]}
        [[ ! ${env_seen[$env_key]+present} ]] || die "Duplicate .env key: $env_key"
        env_seen[$env_key]=1
        if [[ $env_value == \"*\" && ${#env_value} -ge 2 ]] ||
           [[ $env_value == \'*\' && ${#env_value} -ge 2 ]]; then
            env_value=${env_value:1:${#env_value}-2}
        elif [[ $env_value == \"* || $env_value == \'* ]]; then
            die "Unclosed quote for .env key: $env_key"
        fi
        case $env_key in
            AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|AWS_SESSION_TOKEN|AWS_DEFAULT_REGION|AWS_REGION|AWS_PROFILE|AWS_DEFAULT_PROFILE|AWS_SHARED_CREDENTIALS_FILE|AWS_CONFIG_FILE|AWS_ENDPOINT_URL|AWS_ENDPOINT_URL_S3|S3_SOURCE_BUCKET|S3_BUCKET|S3_PREFIX|S3_DEST_BUCKET|S3_DEST_PREFIX|S3_DESTINATION_URI|S3_REGION|S3_ENDPOINT|TIMEZONE)
                if [[ -z ${!env_key:-} ]]; then
                    printf -v "$env_key" '%s' "$env_value"
                    export "$env_key"
                fi
                ;;
            *)
                # Ignore daemon-specific keys (SYNC_MAX_AGE, LOCK_FILE, etc.)
                ;;
        esac
    done < "$path"
}

command -v aws >/dev/null 2>&1 || die 'AWS CLI v2 is required'
[[ $(aws --version 2>&1) == aws-cli/2.* ]] || die 'AWS CLI v2 is required'

if [[ -n $ENV_PATH ]]; then
    [[ -f $ENV_PATH ]] || die "Env file not found: $ENV_PATH"
    load_env_file "$ENV_PATH"
elif [[ -z ${S3_SOURCE_BUCKET:-${S3_BUCKET:-}} || ( -z ${S3_DESTINATION_URI:-} && -z ${S3_DEST_PREFIX:-} ) ]]; then
    if [[ -f "$SCRIPT_DIR/.env" ]]; then
        load_env_file "$SCRIPT_DIR/.env"
    elif [[ -f "$SCRIPT_DIR/../../.env" ]]; then
        load_env_file "$SCRIPT_DIR/../../.env"
    fi
fi

S3_SOURCE_BUCKET=${S3_SOURCE_BUCKET:-${S3_BUCKET:-}}
AWS_DEFAULT_REGION=${AWS_DEFAULT_REGION:-${AWS_REGION:-${S3_REGION:-}}}
DEST_TZ=${TIMEZONE:-$DEST_TZ}

if [[ -z ${S3_DESTINATION_URI:-} && -n ${S3_DEST_PREFIX:-} ]]; then
    dest_bucket_env=${S3_DEST_BUCKET:-$S3_SOURCE_BUCKET}
    dest_prefix_norm=$(normalize_prefix "$S3_DEST_PREFIX")
    [[ -n $dest_bucket_env && -n $dest_prefix_norm ]] || die 'S3_DEST_PREFIX must be non-empty'
    S3_DESTINATION_URI="s3://$dest_bucket_env/$dest_prefix_norm"
fi

has_aws_env_keys=0
if [[ -n ${AWS_ACCESS_KEY_ID:-} && -n ${AWS_SECRET_ACCESS_KEY:-} ]]; then
    has_aws_env_keys=1
    export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY
fi
has_aws_cli_creds=0
home_dir=${HOME:-/tmp}
if [[ -n ${AWS_SHARED_CREDENTIALS_FILE:-} && -f ${AWS_SHARED_CREDENTIALS_FILE} ]] ||
   [[ -n ${AWS_CONFIG_FILE:-} && -f ${AWS_CONFIG_FILE} ]] ||
   [[ -f "$home_dir/.aws/credentials" || -f "$home_dir/.aws/config" ]]; then
    has_aws_cli_creds=1
fi
(( has_aws_env_keys || has_aws_cli_creds )) ||
    die 'Set AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY or configure AWS CLI (~/.aws)'
[[ -n ${AWS_DEFAULT_REGION:-} ]] || die 'Set AWS_DEFAULT_REGION or S3_REGION'
[[ -n ${S3_SOURCE_BUCKET:-} && -n ${S3_DESTINATION_URI:-} ]] ||
    die 'Set S3_BUCKET/S3_SOURCE_BUCKET and S3_DEST_PREFIX/S3_DESTINATION_URI'

export AWS_DEFAULT_REGION
if [[ -n ${AWS_SESSION_TOKEN:-} ]]; then export AWS_SESSION_TOKEN; else unset AWS_SESSION_TOKEN; fi
export AWS_EC2_METADATA_DISABLED=${AWS_EC2_METADATA_DISABLED:-true} AWS_PAGER=''

AWS_ENDPOINT_ARGS=()
endpoint_url=${S3_ENDPOINT:-${AWS_ENDPOINT_URL_S3:-${AWS_ENDPOINT_URL:-}}}
if [[ -n $endpoint_url ]]; then
    AWS_ENDPOINT_ARGS=(--endpoint-url "$endpoint_url")
else
    export AWS_IGNORE_CONFIGURED_ENDPOINT_URLS=true
fi

run_aws() {
    aws "${AWS_ENDPOINT_ARGS[@]}" "$@"
}

valid_bucket() {
    [[ $1 =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ && $1 != *..* ]] ||
        die "Invalid S3 bucket name: $1"
}

valid_prefix() {
    local value=$1 label=$2 part
    [[ -n $value && $value != /* && $value != */ && $value != *//* && $value != *\\* &&
       ! $value =~ [[:cntrl:]] ]] || die "$label must be a non-empty S3 prefix without leading or trailing slashes"
    IFS='/' read -r -a prefix_parts <<< "$value"
    for part in "${prefix_parts[@]}"; do
        [[ $part != . && $part != .. ]] || die "$label contains an invalid component"
    done
}

valid_bucket "$S3_SOURCE_BUCKET"
[[ $S3_DESTINATION_URI == s3://*/* ]] || die 'S3_DESTINATION_URI must be s3://bucket/non-empty-prefix'
destination_rest=${S3_DESTINATION_URI#s3://}
destination_bucket=${destination_rest%%/*}
destination_prefix=$(normalize_prefix "${destination_rest#*/}")
valid_bucket "$destination_bucket"
valid_prefix "$destination_prefix" S3_DESTINATION_URI

for operation in copy-object put-object; do
    skeleton=$(run_aws s3api "$operation" --generate-cli-skeleton input) ||
        die "Cannot inspect AWS CLI $operation support"
    [[ $(printf '%s' "$skeleton" | yq -p=json -r '.IfNoneMatch | tag') == '!!str' ]] ||
        die "Update AWS CLI v2: $operation must support --if-none-match"
done

[[ -f $CONFIG_PATH ]] || die "Config file not found: $CONFIG_PATH"
[[ $(yq -r '.targets | tag' "$CONFIG_PATH") == '!!seq' ]] || die 'Config must contain a targets list'
target_count=$(yq -r '.targets | length' "$CONFIG_PATH") || die 'Cannot read targets'

declare -A pending_keys=()
pending_key_count=0
pending_modified_after_epoch=0
if [[ -n $PENDING_FILE ]]; then
    [[ -f $PENDING_FILE ]] || die "Pending file not found: $PENDING_FILE"
    while IFS= read -r -d '' pkey; do
        [[ -n $pkey ]] || continue
        pending_keys["$pkey"]=1
        pending_key_count=$((pending_key_count + 1))
    done < <(yq -p=json -r -0 '.modified_details.transferred_files[]?.s3_key // empty' "$PENDING_FILE")
    if (( pending_key_count == 0 )); then
        mod_after_str=$(yq -p=json -r '.modified_details.modified_after_utc // ""' "$PENDING_FILE") || mod_after_str=""
        if [[ -n $mod_after_str && $mod_after_str != null ]]; then
            pending_modified_after_epoch=$(date -u -d "$mod_after_str" +%s 2>/dev/null || printf '0')
        fi
    fi
fi

scan_dir=$(mktemp -d "${TMPDIR:-/tmp}/s3-post-process.XXXXXXXX") || die 'Cannot create temporary directory'
plan_file="$scan_dir/plan"
page_file="$scan_dir/page.json"
records_file="$scan_dir/records"
manifest_file="$scan_dir/manifest.csv.gz"
fifo="$scan_dir/manifest.fifo"
gzip_pid=''
cleanup_s3() {
    exec 3>&- || :
    if [[ -n $gzip_pid ]]; then wait "$gzip_pid" || printf 'Error: manifest compression failed\n' >&2; fi
    rm -f -- "$plan_file" "$page_file" "$records_file" "$manifest_file" "$fifo"
    rmdir -- "$scan_dir"
}
trap cleanup_s3 EXIT

run_id="$(date -u +%Y%m%dT%H%M%SZ)-${scan_dir##*.}"
manifest_key="$destination_prefix/_manifests/source-$run_id.csv.gz"
scan_time=$(date -u +'%Y-%m-%dT%H:%M:%SZ')
: > "$plan_file"
mkfifo "$fifo"
gzip -1 < "$fifo" > "$manifest_file" &
gzip_pid=$!
exec 3>"$fifo"
printf 'scan_time_utc,ip,machine_name,source_path,destination_path,size_bytes,modified_time_utc,etag\n' >&3

head_object_etag() {
    local bucket=$1 key=$2 raw_etag=""
    if raw_etag=$(run_aws s3api head-object --bucket "$bucket" --key "$key" --query ETag --output text 2>/dev/null); then
        if [[ -n $raw_etag && $raw_etag != None && $raw_etag != null ]]; then
            strip_etag_quotes "$raw_etag"
            return 0
        fi
    fi
    return 1
}

record_object() {
    local key=$1 size=$2 modified=$3 etag=$4 extracted_date=$5
    local relative rest part date_value='' i output_root output_key obj_epoch dst_etag src_etag_clean
    [[ $key == "$source_prefix/"* ]] || die "Unexpected source key in listing: $key"
    relative=${key#"$source_prefix/"}
    if [[ $relative == */ ]]; then
        [[ $size == 0 ]] || die "Non-empty folder-marker object cannot be copied safely: $key"
        return
    fi
    if [[ -z $relative ]]; then
        [[ $size == 0 ]] || die "Non-empty source prefix marker cannot be copied safely: $key"
        return
    fi
    [[ $relative != /* && $relative != *//* ]] || die "Invalid source key: $key"
    [[ $relative != *'?versionId='* ]] || die "Unsupported source key containing ?versionId=: $key"
    [[ $size =~ ^[0-9]+$ ]] || die "Invalid source object size: $key"
    (( size <= 5368709120 )) || die "Object exceeds the 5 GiB copy limit: $key"
    [[ -n $etag && $etag != null && -n $modified && $modified != null ]] ||
        die "Missing ETag or last-modified timestamp: $key"

    if (( pending_key_count > 0 )); then
        [[ ${pending_keys[$key]+present} ]] || return 0
    elif (( pending_modified_after_epoch > 0 )); then
        obj_epoch=$(date -u -d "$modified" +%s 2>/dev/null || printf '0')
        if (( obj_epoch > 0 && obj_epoch < pending_modified_after_epoch )); then
            return 0
        fi
    fi

    rest=$relative
    if [[ $date_from == directory ]]; then
        for ((i=0; i<date_depth; i++)); do
            [[ $rest == */* ]] || die "Missing date directory or log name: $key"
            part=${rest%%/*}
            [[ -n $part && $part != . && $part != .. ]] || die "Invalid date directory: $key"
            date_value="${date_value:+$date_value/}$part"
            rest=${rest#*/}
        done
        parse_date "$date_value"
    elif [[ $date_from == filename ]]; then
        [[ $extracted_date != '__NO_MATCH__' && -n $extracted_date ]] ||
            die "Filename does not match date pattern: $key"
        parse_date "$extracted_date"
    else
        PARSED_DATE=$(TZ="$DEST_TZ" date -d "$modified" +%Y-%m-%d) ||
            die "Cannot derive date from LastModified '$modified' for: $key"
    fi

    [[ -n $rest && $rest != */../* && $rest != ../* && $rest != */.. &&
       $rest != */./* && $rest != ./* && $rest != */. ]] || die "Invalid log path: $key"
    if [[ $layout == files ]]; then
        [[ $rest != */* ]] || die "Expected a flat log file: $key"
    else
        [[ $rest == */* && -n ${rest#*/} ]] || die "Expected a board folder and log file: $key"
    fi

    output_root="$destination_prefix"
    if [[ -n $plan ]]; then output_root+="/$plan"; fi
    if [[ -n $bay ]]; then output_root+="/$bay"; fi
    if [[ -n $side ]]; then output_root+="/$side"; fi
    output_root+="/$name/$PARSED_DATE"
    output_key="$output_root/$rest"

    target_objects=$((target_objects + 1))

    src_etag_clean=$(strip_etag_quotes "$etag")
    local copy_mode="create"
    if dst_etag=$(head_object_etag "$destination_bucket" "$output_key"); then
        if [[ $dst_etag == "$src_etag_clean" ]]; then
            return 0
        elif [[ $daily_append == true ]]; then
            copy_mode="overwrite"
        else
            die "Destination object already exists with different ETag: s3://$destination_bucket/$output_key"
        fi
    fi

    local original="s3://$S3_SOURCE_BUCKET/$key"
    local target="s3://$destination_bucket/$output_key"
    printf '"%s","%s","%s","%s","%s","%s","%s","%s"\n' \
        "${scan_time//\"/\"\"}" "${ip//\"/\"\"}" "${name//\"/\"\"}" \
        "${original//\"/\"\"}" "${target//\"/\"\"}" "$size" "${modified//\"/\"\"}" "${etag//\"/\"\"}" >&3
    printf '%s\0%s\0%s\0%s\0' "$key" "$output_key" "$etag" "$copy_mode" >> "$plan_file"
    object_count=$((object_count + 1))
}

declare -A seen_names=()
enabled_count=0
matched_filter=0
object_count=0
for ((index=0; index<target_count; index++)); do
    enabled_tag=$(yq -r ".targets[$index].enabled | tag" "$CONFIG_PATH") || die 'Cannot read enabled'
    if [[ $enabled_tag == '!!null' ]]; then enabled=true
    elif [[ $enabled_tag == '!!bool' ]]; then enabled=$(yq -r ".targets[$index].enabled" "$CONFIG_PATH")
    else die 'Target enabled must be true or false'; fi
    [[ $enabled == true ]] || continue

    name="target $index"
    get_string name; name=$FIELD; component "$name" name
    name_key=${name,,}
    [[ ! ${seen_names[$name_key]+present} ]] || die "Duplicate target name: $name"
    seen_names[$name_key]=1

    if [[ -n $FILTER_TARGET && $name != "$FILTER_TARGET" ]]; then
        continue
    fi
    matched_filter=1
    enabled_count=$((enabled_count + 1))

    plan=""
    if get_optional_string plan_no; then plan=$FIELD; component "$plan" plan_no; fi
    bay=""
    if get_optional_string bay_no; then bay=$FIELD; component "$bay" bay_no; fi
    side=""
    if get_optional_string side; then
        side=$FIELD
        [[ $side == TOP || $side == BOT ]] || die "$name: side must be TOP or BOT"
    fi

    daily_append_tag=$(yq -r ".targets[$index].daily_append | tag" "$CONFIG_PATH") || daily_append_tag='!!null'
    if [[ $daily_append_tag == '!!bool' ]]; then
        daily_append=$(yq -r ".targets[$index].daily_append" "$CONFIG_PATH")
    else
        daily_append=false
    fi

    get_string ip; ip=$FIELD

    if [[ -n $OVERRIDE_SOURCE_PREFIX ]]; then
        source_prefix=$(normalize_prefix "$OVERRIDE_SOURCE_PREFIX")
    elif get_optional_string source.s3_prefix; then
        source_prefix=$(normalize_prefix "$FIELD")
    else
        base_env_prefix=$(normalize_prefix "${S3_PREFIX:-}")
        [[ -n $base_env_prefix ]] || die "$name: set source.s3_prefix or S3_PREFIX"
        get_string smb_share; smb_share_val=$(normalize_prefix "$FIELD")
        smb_subpath_val=""
        if get_optional_string smb_subpath; then smb_subpath_val=$(normalize_prefix "$FIELD"); fi
        source_prefix="$base_env_prefix/$name/$smb_share_val"
        if [[ -n $smb_subpath_val ]]; then source_prefix+="/$smb_subpath_val"; fi
    fi
    valid_prefix "$source_prefix" "$name: source_prefix"

    if [[ -n $OVERRIDE_LIST_PREFIX ]]; then
        list_prefix=$(normalize_prefix "$OVERRIDE_LIST_PREFIX")
    else
        list_prefix=$source_prefix
    fi
    valid_prefix "$list_prefix" "$name: list_prefix"

    if [[ $S3_SOURCE_BUCKET == "$destination_bucket" ]]; then
        [[ $source_prefix != "$destination_prefix" && $source_prefix != "$destination_prefix/"* &&
           $destination_prefix != "$source_prefix/"* ]] ||
            die "$name: source and destination prefixes must not overlap"
    fi

    if get_optional_string source.layout; then
        layout=$FIELD
    elif get_optional_string layout; then
        layout=$FIELD
    else
        max_depth_val=$(yq -r ".targets[$index].max_depth // \"null\"" "$CONFIG_PATH") || max_depth_val="null"
        if [[ $max_depth_val == 1 ]]; then layout=files; else layout=board_folders; fi
    fi
    [[ $layout == files || $layout == board_folders ]] || die "$name: invalid layout ($layout)"

    date_format=""
    if get_optional_string source.date.from; then
        date_from=$FIELD
        get_string source.date.format; date_format=$FIELD
    elif get_optional_string date_format; then
        date_from=directory
        date_format=$FIELD
    elif get_optional_string date_pattern; then
        date_from=filename
    else
        date_from=modified
    fi

    if [[ $date_from == directory ]]; then
        prepare_date_format "$date_format"
        [[ $date_format != /* && $date_format != */ && $date_format != *//* && $date_format != *\\* ]] ||
            die "$name: invalid date directory format"
        slashes=${date_format//[^\/]/}
        date_depth=$((${#slashes}+1))
        query='.Contents[]? | [.Key, .Size, .LastModified, .ETag, ""] | .[]'
    elif [[ $date_from == filename ]]; then
        if get_optional_string source.date.pattern; then
            date_pattern=$FIELD
        elif get_optional_string date_pattern; then
            date_pattern=$FIELD
        else
            die "$name: date_pattern is required when date_from is filename"
        fi
        if get_optional_string source.date.format; then
            date_format=$FIELD
        else
            date_format='%Y-%m-%d'
        fi
        prepare_date_format "$date_format"
        [[ $date_pattern == *'(?P<date>'* ]] || die "$name: regex needs a named date group"
        DATE_PATTERN=$date_pattern yq -n -r '"validation" | capture(strenv(DATE_PATTERN))' >/dev/null ||
            die "$name: invalid or unsupported filename regex"
        query='.Contents[]? | [.Key, .Size, .LastModified, .ETag, ((.Key | split("/") | .[-1] | capture(strenv(DATE_PATTERN)) | .date) // "__NO_MATCH__")] | .[]'
        export DATE_PATTERN=$date_pattern
    elif [[ $date_from == modified ]]; then
        query='.Contents[]? | [.Key, .Size, .LastModified, .ETag, ""] | .[]'
    else
        die "$name: unsupported date source '$date_from'"
    fi

    token=''
    target_objects=0
    while :; do
        arguments=(s3api list-objects-v2 --bucket "$S3_SOURCE_BUCKET" --prefix "$list_prefix/" --max-keys 1000 --no-paginate --output json)
        if [[ -n $token ]]; then arguments+=(--continuation-token "$token"); fi
        run_aws "${arguments[@]}" > "$page_file" || die "$name: failed to list source objects"
        yq -p=json -r -0 "$query" "$page_file" > "$records_file" || die "$name: invalid S3 listing response"
        while IFS= read -r -d '' key; do
            IFS= read -r -d '' size && IFS= read -r -d '' modified &&
                IFS= read -r -d '' etag && IFS= read -r -d '' extracted_date ||
                die "$name: incomplete S3 listing response"
            record_object "$key" "$size" "$modified" "$etag" "$extracted_date"
        done < "$records_file"
        truncated=$(yq -p=json -r '.IsTruncated' "$page_file") || die 'Cannot read S3 pagination status'
        if [[ $truncated == false ]]; then break; fi
        [[ $truncated == true ]] || die 'Invalid S3 pagination status'
        next_token=$(yq -p=json -r '.NextContinuationToken' "$page_file") || die 'Cannot read continuation token'
        [[ -n $next_token && $next_token != null && $next_token != "$token" ]] || die 'Invalid S3 continuation token'
        token=$next_token
    done
    if [[ -z $FILTER_TARGET ]]; then
        (( target_objects > 0 )) || die "$name: no source objects found under $list_prefix/"
    fi
    printf 'Inventoried %s objects for %s.\n' "$target_objects" "$name"
done

if [[ -n $FILTER_TARGET && $matched_filter == 0 ]]; then
    die "Enabled target not found in config: $FILTER_TARGET"
fi
(( enabled_count > 0 )) || die 'Config has no enabled targets'

exec 3>&-
if ! wait "$gzip_pid"; then gzip_pid=''; die 'Manifest compression failed'; fi
gzip_pid=''

if (( object_count == 0 )); then
    printf 'No new or changed objects to copy.\n'
    exit 0
fi

run_aws s3api put-object --bucket "$destination_bucket" --key "$manifest_key" --body "$manifest_file" \
    --if-none-match '*' --content-type 'text/csv' --content-encoding gzip --output json > /dev/null ||
    die 'Failed to upload source manifest'
printf 'Source manifest: s3://%s/%s\n' "$destination_bucket" "$manifest_key"

copied=0
while IFS= read -r -d '' key; do
    IFS= read -r -d '' output_key && IFS= read -r -d '' etag && IFS= read -r -d '' copy_mode ||
        die 'Incomplete copy plan'
    copy_args=(
        s3api copy-object
        --bucket "$destination_bucket"
        --key "$output_key"
        --copy-source "$S3_SOURCE_BUCKET/$key"
        --copy-source-if-match "$etag"
        --output json
    )
    if [[ $copy_mode != overwrite ]]; then
        copy_args+=(--if-none-match '*')
    fi
    run_aws "${copy_args[@]}" > /dev/null ||
        die "Copy failed or source/destination changed: s3://$S3_SOURCE_BUCKET/$key"
    copied=$((copied + 1))
    printf 'Copied s3://%s/%s -> s3://%s/%s\n' "$S3_SOURCE_BUCKET" "$key" "$destination_bucket" "$output_key"
done < "$plan_file"
printf 'Copied %s objects.\n' "$copied"
