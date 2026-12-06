'use strict';
// Map-only metadata enrichment. Never modifies Docker resources or forwarding.
const Docker = require('dockerode');
const meta = 'org.seedsecuritylabs.seedemu.meta.';
const originalContainers = Docker.prototype.listContainers;
const originalNetworks = Docker.prototype.listNetworks;

function point(labels) {
    const lat = labels?.[meta + 'geo.lat'];
    const lon = labels?.[meta + 'geo.lon'];
    if (lat == null || lon == null || lat === '' || lon === '') return undefined;
    const a = Number(lat), b = Number(lon);
    return Number.isFinite(a) && Number.isFinite(b) && Math.abs(a) <= 90 && Math.abs(b) <= 180 ? [a, b] : undefined;
}
function mean(points) {
    if (!points.length) return undefined;
    let x = 0, y = 0, z = 0;
    for (const [latitude, longitude] of points) {
        const lat = latitude * Math.PI / 180, lon = longitude * Math.PI / 180;
        x += Math.cos(lat) * Math.cos(lon);
        y += Math.cos(lat) * Math.sin(lon);
        z += Math.sin(lat);
    }
    const magnitude = Math.hypot(x, y, z);
    return magnitude > 1e-9 ? [Math.asin(z / magnitude) * 180 / Math.PI, Math.atan2(y, x) * 180 / Math.PI] : undefined;
}
function cityKey(row) {
    const labels = row.Labels || {};
    return `${labels['com.docker.compose.project'] || ''}/${labels[meta + 'asn'] || ''}`;
}
function withPoint(row, coordinates, source) {
    return coordinates ? {...row, Labels: {...row.Labels,
        [meta + 'geo.lat']: String(coordinates[0]),
        [meta + 'geo.lon']: String(coordinates[1]),
        [meta + 'geo.source']: source}} : row;
}
function enrichContainers(rows) {
    const cities = new Map();
    for (const row of rows) {
        const coordinates = point(row.Labels);
        if (coordinates && !cities.has(cityKey(row))) cities.set(cityKey(row), coordinates);
    }
    return rows.map(row => point(row.Labels) ? row : withPoint(row,
        cities.get(cityKey(row)), 'example-as-city-inheritance'));
}
function enrichNetworks(rows, containers) {
    return rows.map(row => {
        if (point(row.Labels)) return row;
        // Match actual Docker network identity, never ambiguous names or IP pools.
        const attached = containers.filter(node => Object.values(node.NetworkSettings?.Networks || {})
            .some(network => network.NetworkID === row.Id));
        const unique = new Map();
        for (const node of attached) {
            const coordinates = point(node.Labels);
            if (coordinates) unique.set(coordinates.join(','), coordinates);
        }
        return withPoint(row, mean([...unique.values()]), 'example-attached-city-centroid');
    });
}
Docker.prototype.listContainers = function(options, callback) {
    if (typeof options === 'function') { callback = options; options = undefined; }
    if (callback) return originalContainers.call(this, options, (error, rows) =>
        error ? callback(error) : callback(null, enrichContainers(rows)));
    return originalContainers.call(this, options).then(enrichContainers);
};
Docker.prototype.listNetworks = function(options, callback) {
    if (typeof options === 'function') { callback = options; options = undefined; }
    const discover = () => Promise.all([
        originalNetworks.call(this, options),
        originalContainers.call(this, {})
    ]).then(([rows, nodes]) => enrichNetworks(rows, enrichContainers(nodes)));
    if (callback) { discover().then(rows => callback(null, rows), error => callback(error)); return; }
    return discover();
};
