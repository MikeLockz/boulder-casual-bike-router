use std::f64::consts::PI;

pub const EARTH_RADIUS_METERS: f64 = 6_371_000.0;

#[inline]
pub fn haversine_distance(lat1: f64, lon1: f64, lat2: f64, lon2: f64) -> f64 {
    let phi1 = lat1.to_radians();
    let phi2 = lat2.to_radians();
    let d_phi = (lat2 - lat1).to_radians();
    let d_lam = (lon2 - lon1).to_radians();
    let sin_dp = (d_phi * 0.5).sin();
    let sin_dl = (d_lam * 0.5).sin();
    let a = sin_dp * sin_dp + phi1.cos() * phi2.cos() * sin_dl * sin_dl;
    if a >= 1.0 {
        return EARTH_RADIUS_METERS * PI;
    }
    if a <= 0.0 {
        return 0.0;
    }
    EARTH_RADIUS_METERS * 2.0 * a.sqrt().atan2((1.0 - a).sqrt())
}

#[inline]
pub fn point_to_segment_distance(
    lat: f64,
    lon: f64,
    lat1: f64,
    lon1: f64,
    lat2: f64,
    lon2: f64,
) -> f64 {
    let avg_lat = ((lat + lat1 + lat2) / 3.0).to_radians();
    let lat_scale = 111_000.0;
    let lon_scale = 111_000.0 * avg_lat.cos();

    let py = (lat - lat1) * lat_scale;
    let px = (lon - lon1) * lon_scale;

    let sey = (lat2 - lat1) * lat_scale;
    let sex = (lon2 - lon1) * lon_scale;

    let seg_len_sq = sex * sex + sey * sey;
    if seg_len_sq == 0.0 {
        return (px * px + py * py).sqrt();
    }

    let t = ((px * sex + py * sey) / seg_len_sq).clamp(0.0, 1.0);
    let dx = px - t * sex;
    let dy = py - t * sey;
    (dx * dx + dy * dy).sqrt()
}

#[inline]
pub fn get_segment_bearing(lat1: f64, lon1: f64, lat2: f64, lon2: f64) -> f64 {
    let dlon = (lon2 - lon1).to_radians();
    let lat1_r = lat1.to_radians();
    let lat2_r = lat2.to_radians();

    let y = dlon.sin() * lat2_r.cos();
    let x = lat1_r.cos() * lat2_r.sin() - lat1_r.sin() * lat2_r.cos() * dlon.cos();
    let bearing = y.atan2(x).to_degrees();
    (bearing + 360.0) % 360.0
}

#[inline]
pub fn bearing_difference_undirected(b1: f64, b2: f64) -> f64 {
    let mut diff = (b1 - b2).abs() % 360.0;
    if diff > 180.0 {
        diff = 360.0 - diff;
    }
    if diff > 90.0 {
        diff = 180.0 - diff;
    }
    diff
}
