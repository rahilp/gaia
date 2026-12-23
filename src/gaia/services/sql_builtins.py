"""The built-in SQL functions that SQL GAIA did not write may call (``sqlsafe``).

The names are what a Databricks SQL warehouse lists with ``SHOW SYSTEM FUNCTIONS`` (2026-12-22), less the ones
that do more than compute on their arguments: they read secrets, files, streams, logs or another system, call
a model or a URL, run JVM code, write a file, or stop the statement with an error. ``sqlsafe.DENIED_FUNCTIONS``
names the ones a draft is most likely to try, for a clearer message. Local Spark's built-ins are all in the
warehouse's list.

A name that isn't here is refused. That is what keeps a function someone created in the workspace, which can
run any code and send what it is given anywhere, out of SQL nobody has reviewed: Spark looks for a function by
its short name among the built-ins first and in the session's schema second. A built-in that a newer runtime
adds, or a function of the customer's own, is allowed with ``sql.extra_functions`` in ``gaia.yaml``.
"""

from __future__ import annotations

_NAMES = """
    abs acos acosh add_months aes_decrypt aes_encrypt agg aggregate and any any_value
    approx_count_distinct approx_percentile approx_top_k approx_top_k_accumulate approx_top_k_combine
    approx_top_k_estimate array array_agg array_append array_compact array_contains array_distinct
    array_except array_insert array_intersect array_join array_max array_min array_position
    array_prepend array_remove array_repeat array_size array_sort array_union arrays_overlap arrays_zip
    ascii asin asinh atan atan2 atanh avg base64 between bigint bin binary bit_and bit_count bit_get
    bit_length bit_or bit_reverse bit_xor bitmap_and bitmap_and_agg bitmap_andnot bitmap_bit_position
    bitmap_bucket_number bitmap_construct_agg bitmap_count bitmap_or bitmap_or_agg bitmap_xor
    bitmap_xor_agg bool_and bool_or boolean bround btrim cardinality case cast cbrt ceil ceiling char
    char_length character_length charindex chr classifier coalesce collate collation collect_list
    collect_set collect_union concat concat_ws contains conv convert_timezone corr cos cosh cot count
    count_if count_min_sketch counter_diff covar_pop covar_samp crc32 csc cume_dist curdate
    current_catalog current_database current_date current_decfloat_rounding_mode current_metastore
    current_path current_recipient current_schema current_time current_timestamp current_timezone
    current_user current_version date date_add date_diff date_format date_from_unix_date date_part
    date_sub date_trunc dateadd datediff datepart day dayname dayofmonth dayofweek dayofyear decimal
    decode degrees dense_rank div double e element_at elt encode endswith equal_null every exists exp
    explode explode_outer expm1 extract factorial farm_fingerprint filter find_in_set first first_value
    flatten float floor forall format_number format_string from_base32 from_csv from_json from_unixtime
    from_utc_timestamp from_xml get get_json_object getbit getdate greatest grouping grouping_id
    h3_boundaryasgeojson h3_boundaryaswkb h3_boundaryaswkt h3_centerasgeojson h3_centeraswkb
    h3_centeraswkt h3_compact h3_coverash3 h3_coverash3string h3_distance h3_getpentagoncellids
    h3_h3tostring h3_hexring h3_ischildof h3_ispentagon h3_isvalid h3_kring h3_kringdistances
    h3_longlatash3 h3_longlatash3string h3_maxchild h3_minchild h3_pointash3 h3_pointash3string
    h3_polyfillash3 h3_polyfillash3string h3_resolution h3_stringtoh3 h3_tessellateaswkb h3_tochildren
    h3_toparent h3_try_coverash3 h3_try_coverash3string h3_try_distance h3_try_polyfillash3
    h3_try_polyfillash3string h3_try_tessellateaswkb h3_try_validate h3_uncompact h3_validate hash hex
    histogram_numeric hll_sketch_agg hll_sketch_estimate hll_union hll_union_agg hmac hour hypot if iff
    ifnull ilike in in_timerange initcap inline inline_outer input_file_block_length
    input_file_block_start input_file_name instr int ip_as_binary ip_as_string ip_cidr ip_cidr_contains
    ip_host ip_network ip_network_first ip_network_last ip_prefix_length ip_version
    is_account_group_member is_member is_valid_utf8 is_valid_variant is_variant_null isearch isnan
    isnotnull isnull jaro_winkler_similarity json_array json_array_length json_exists json_object_keys
    json_query json_tuple json_typeof json_value kll_merge_agg_bigint kll_merge_agg_double
    kll_merge_agg_float kll_sketch_agg_bigint kll_sketch_agg_double kll_sketch_agg_float
    kll_sketch_get_n_bigint kll_sketch_get_n_double kll_sketch_get_n_float
    kll_sketch_get_quantile_bigint kll_sketch_get_quantile_double kll_sketch_get_quantile_float
    kll_sketch_get_rank_bigint kll_sketch_get_rank_double kll_sketch_get_rank_float
    kll_sketch_merge_bigint kll_sketch_merge_double kll_sketch_merge_float kll_sketch_to_string_bigint
    kll_sketch_to_string_double kll_sketch_to_string_float kurtosis lag last last_day last_value lcase
    lead least left len length levenshtein like listagg ln localtime localtimestamp locate log log10
    log1p log2 lower lpad ltrim luhn_check make_date make_dt_interval make_interval make_time
    make_timestamp make_timestamp_ltz make_timestamp_ntz make_valid_utf8 make_ym_interval map map_concat
    map_contains_key map_entries map_filter map_from_arrays map_from_entries map_keys map_values
    map_zip_with mask match_number max max_by md5 mean measure median min min_by minute mod mode
    monotonically_increasing_id month monthname months_between named_struct nanvl negative next next_day
    normalize not now nth_value ntile nullif nullifzero nvl nvl2 octet_length or overlay parse_json
    parse_timestamp parse_url percent_rank percentile percentile_approx percentile_cont percentile_disc
    pi pmod posexplode posexplode_outer position positive pow power prev printf quarter quote radians
    rand randn random randstr range rank reduce regexp regexp_count regexp_extract regexp_extract_all
    regexp_instr regexp_like regexp_replace regexp_substr regr_avgx regr_avgy regr_count regr_intercept
    regr_r2 regr_slope regr_sxx regr_sxy regr_syy repeat replace reverse right rint rlike round
    row_number rpad rtrim schema_of_csv schema_of_json schema_of_json_agg schema_of_variant
    schema_of_variant_agg schema_of_xml search search_ip search_substring search_word sec second
    sentences sequence session_user session_window sha sha1 sha2 shiftleft shiftright shiftrightunsigned
    shuffle sign signum sin sinh size skewness slice smallint some sort_array soundex space
    spark_partition_id split split_part sqrt st_addpoint st_area st_asbinary st_asewkb st_asewkt
    st_asgeojson st_astext st_aswkb st_aswkt st_azimuth st_boundary st_buffer st_centroid
    st_closestpoint st_collect st_collect_agg st_concavehull st_contains st_convexhull st_covers
    st_crosses st_difference st_dimension st_disjoint st_distance st_distancesphere st_distancespheroid
    st_dump st_dwithin st_endpoint st_envelope st_envelope_agg st_equals st_estimatesrid st_exteriorring
    st_flipcoordinates st_force2d st_geogfromewkt st_geogfromgeojson st_geogfromtext st_geogfromwkb
    st_geogfromwkt st_geohash st_geometryn st_geometrytype st_geomfromewkb st_geomfromewkt
    st_geomfromgeohash st_geomfromgeojson st_geomfromtext st_geomfromwkb st_geomfromwkt st_interiorringn
    st_intersection st_intersects st_isempty st_isvalid st_length st_m st_makeenvelope st_makeline
    st_makepoint st_makepolygon st_makevalid st_multi st_ndims st_npoints st_nrings st_numgeometries
    st_numinteriorrings st_numpoints st_overlaps st_perimeter st_point st_pointfromgeohash st_pointn
    st_pointonsurface st_removepoint st_reverse st_rotate st_scale st_setpoint st_setsrid st_simplify
    st_snaptogrid st_srid st_startpoint st_touches st_transform st_translate st_union st_union_agg
    st_within st_x st_xmax st_xmin st_y st_ymax st_ymin st_z st_zmax st_zmin stack startswith std stddev
    stddev_pop stddev_samp str_to_map string string_agg stringdecode struct substr substring
    substring_index sum tan tanh theta_difference theta_intersection theta_intersection_agg
    theta_sketch_agg theta_sketch_estimate theta_union theta_union_agg time time_bucket time_diff
    time_from_micros time_from_millis time_from_seconds time_to_micros time_to_millis time_to_seconds
    time_trunc timerange_now timestamp timestamp_micros timestamp_millis timestamp_nanos
    timestamp_seconds tinyint to_base32 to_binary to_char to_csv to_date to_geography to_geometry
    to_json to_number to_time to_timestamp to_timestamp_ltz to_timestamp_ntz to_unix_timestamp
    to_utc_timestamp to_varchar to_variant_object to_xml transform transform_keys transform_values
    translate trim trim_array trunc truncate try_add try_aes_decrypt try_avg try_divide try_element_at
    try_ip_as_binary try_ip_as_string try_ip_cidr try_ip_host try_make_interval try_make_timestamp
    try_make_timestamp_ltz try_make_timestamp_ntz try_mod try_multiply try_parse_json
    try_parse_timestamp try_parse_url try_remainder try_subtract try_sum try_to_binary try_to_date
    try_to_geography try_to_geometry try_to_number try_to_time try_to_timestamp try_url_decode
    try_validate_utf8 try_variant_array_append try_variant_get try_variant_insert try_variant_set
    try_zstd_decompress tuple_difference_double tuple_difference_integer tuple_difference_theta_double
    tuple_difference_theta_integer tuple_intersection_agg_double tuple_intersection_agg_integer
    tuple_intersection_double tuple_intersection_integer tuple_intersection_theta_double
    tuple_intersection_theta_integer tuple_sketch_agg_double tuple_sketch_agg_integer
    tuple_sketch_estimate_double tuple_sketch_estimate_integer tuple_sketch_summary_double
    tuple_sketch_summary_integer tuple_sketch_theta_double tuple_sketch_theta_integer
    tuple_union_agg_double tuple_union_agg_integer tuple_union_double tuple_union_integer
    tuple_union_theta_double tuple_union_theta_integer typeof ucase unbase64 unhex uniform unix_date
    unix_micros unix_millis unix_nanos unix_seconds unix_timestamp upper url_decode url_encode user uuid
    validate_utf8 var_pop var_samp variance variant_array_append variant_delete variant_explode
    variant_explode_outer variant_from_arrays variant_from_entries variant_get variant_insert
    variant_pick variant_set variant_strip_nulls vector_avg vector_cosine_similarity
    vector_inner_product vector_l2_distance vector_norm vector_normalize vector_sum version weekday
    weekofyear when width_bucket window window_time xpath xpath_boolean xpath_double xpath_float
    xpath_int xpath_long xpath_number xpath_short xpath_string xxh3_128 xxh3_64 xxhash64 year zeroifnull
    zip_with zstd_compress zstd_decompress
"""

BUILTINS = frozenset(_NAMES.split())

# The built-ins that make one value of many rows, which is what a KPI's formula must do. They are the ones
# local Spark's function registry puts in its group of aggregates, and of those only Databricks has, the
# ones the warehouse describes as an aggregate (``DESCRIBE FUNCTION EXTENDED``, 2026-12-23). GROUPING and
# GROUPING_ID say which rows are totals and the ranking functions number rows: neither makes a KPI.
_AGGREGATES = """
    agg any any_value approx_count_distinct approx_percentile approx_top_k approx_top_k_accumulate
    approx_top_k_combine array_agg avg bit_and bit_or bit_xor bitmap_and_agg bitmap_construct_agg
    bitmap_or_agg bitmap_xor_agg bool_and bool_or collect_list collect_set collect_union corr count
    count_if count_min_sketch covar_pop covar_samp every first first_value histogram_numeric
    hll_sketch_agg hll_union_agg kll_merge_agg_bigint kll_merge_agg_double kll_merge_agg_float
    kll_sketch_agg_bigint kll_sketch_agg_double kll_sketch_agg_float kurtosis last last_value listagg
    max max_by mean measure median min min_by mode percentile percentile_approx percentile_cont
    percentile_disc regr_avgx regr_avgy regr_count regr_intercept regr_r2 regr_slope regr_sxx regr_sxy
    regr_syy schema_of_json_agg schema_of_variant_agg skewness some st_collect_agg st_envelope_agg
    st_union_agg std stddev stddev_pop stddev_samp string_agg sum theta_intersection_agg
    theta_sketch_agg theta_union_agg try_avg try_sum tuple_intersection_agg_double
    tuple_intersection_agg_integer tuple_sketch_agg_double tuple_sketch_agg_integer
    tuple_union_agg_double tuple_union_agg_integer var_pop var_samp variance vector_avg vector_sum
"""

AGGREGATES = frozenset(_AGGREGATES.split())

# The built-ins that make several rows of one (Spark's group of generators, JSON_TUPLE and the two only
# Databricks has), and the time windows, which do the same or need a GROUP BY.
MANY_ROWS = frozenset(
    "explode explode_outer inline inline_outer json_tuple posexplode posexplode_outer session_window stack "  # noqa: SIM905
    "variant_explode variant_explode_outer window window_time".split()
)
