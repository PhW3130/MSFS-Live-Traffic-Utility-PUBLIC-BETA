<?php
// Exercise the production OpenSky normalizer without including the HTTP endpoint.
$source = file_get_contents(__DIR__ . '/../proxy/index.php');
$start = strpos($source, 'function ltu_opensky_to_adsb(');
if ($start === false) throw new RuntimeException('OpenSky normalizer not found');
$open = strpos($source, '{', $start);
if ($open === false) throw new RuntimeException('OpenSky normalizer body not found');
$depth = 0;
$end = false;
for ($i = $open, $n = strlen($source); $i < $n; ++$i) {
    if ($source[$i] === '{') ++$depth;
    elseif ($source[$i] === '}' && --$depth === 0) { $end = $i + 1; break; }
}
if ($end === false) throw new RuntimeException('OpenSky normalizer is not balanced');

define('LTU_MAX_AC', 30000);
eval(substr($source, $start, $end - $start));

$stampStart = strpos($source, 'function ltu_add_position_timestamps(');
if ($stampStart === false) throw new RuntimeException('Position timestamp helper not found');
$stampOpen = strpos($source, '{', $stampStart);
$depth = 0;
$stampEnd = false;
for ($i = $stampOpen, $n = strlen($source); $i < $n; ++$i) {
    if ($source[$i] === '{') ++$depth;
    elseif ($source[$i] === '}' && --$depth === 0) { $stampEnd = $i + 1; break; }
}
if ($stampEnd === false) throw new RuntimeException('Position timestamp helper is not balanced');
eval(substr($source, $stampStart, $stampEnd - $stampStart));
$stamped = ltu_add_position_timestamps(array(
    array('hex' => 'abc123', 'seen_pos' => 2.5),
    array('hex' => 'def456', 'seen_pos' => 2.5, 'time_position' => 90.0),
), 100.0);
if ($stamped[0]['time_position'] !== 97.5 || $stamped[1]['time_position'] !== 90.0) {
    throw new RuntimeException('Cached records did not retain an absolute position time');
}

$payload = array('states' => array(
    array('abc123', ' ab123  ', 'United States', 90, 95, -71.0, 42.0,
          1000.0, false, 200.0, 90.5, 1.0, null, 1100.0, '7700', false, 0),
    array('def456', 'ground', 'United States', 1, 1, 10.0, 20.0,
          null, true, 0.0, null, null, null, null, null, false, 0),
    array('ghi789', 'geo only', 'United States', 1, 1, 11.0, 21.0,
          null, false, 20.0, 180.0, null, null, 900.0, null, false, 0),
    array('bad', 'no position', 'Unknown', 1, 1, null, null,
          null, false, null, null, null, null, null, null, false, 0)
));
$result = ltu_opensky_to_adsb($payload, 100.0);
if (!is_array($result) || count($result['ac']) !== 3) {
    throw new RuntimeException('Expected three positioned aircraft');
}
$first = $result['ac'][0];
if ($first['hex'] !== 'abc123' || $first['flight'] !== 'AB123'
    || $first['lat'] !== 42.0 || $first['lon'] !== -71.0
    || $first['alt_baro'] !== 3281 || $first['alt_geom'] !== 3609
    || $first['on_ground'] !== false || $first['gs'] !== 388.8
    || $first['seen_pos'] !== 10.0 || $first['time_position'] !== 90.0
    || $first['track'] !== 90.5 || $first['baro_rate'] !== 197
    || $first['squawk'] !== '7700' || $first['src'] !== 'opensky') {
    throw new RuntimeException('OpenSky units/fields were not normalized correctly');
}
if ($result['ac'][1]['alt_baro'] !== 'ground'
    || $result['ac'][1]['alt_geom'] !== null
    || $result['ac'][1]['on_ground'] !== true) {
    throw new RuntimeException('Ground altitude was not preserved');
}
if ($result['ac'][2]['alt_baro'] !== null
    || $result['ac'][2]['alt_geom'] !== 2953) {
    throw new RuntimeException('Geometric altitude was incorrectly mapped to barometric altitude');
}
if (ltu_opensky_to_adsb(array('states' => 'invalid')) !== null
    || ltu_opensky_to_adsb(array()) !== null) {
    throw new RuntimeException('Invalid OpenSky payload should be rejected');
}
echo "OpenSky PHP normalization checks passed\n";
