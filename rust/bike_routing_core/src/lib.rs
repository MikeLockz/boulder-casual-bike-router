pub mod builder;
pub mod cache;
pub mod classify;
pub mod elevation;
pub mod geo;
pub mod graph;
pub mod router;
pub mod spatial;
pub mod weights;

#[cfg(feature = "python")]
pub mod py_bindings;

#[cfg(test)]
mod tests {
    use crate::classify::{
        bike_edge_direction, compute_is_major_from_tags, get_way_class_and_multiplier,
        TravelDirection, HW_BUSY_BIT,
    };
    use crate::geo::{
        bearing_difference_undirected, get_segment_bearing, haversine_distance,
        point_to_segment_distance,
    };
    use crate::weights::{
        compute_edge_cost, BikeRouteCode, FacilityCode, InfraType, OffstreetCode, RouteWeights,
        StressCode, ARTERIAL_SIGNAL_WAIT_METERS, FLAG_DIVIDED_ARTERIAL_CROSSING, FLAG_IS_MAJOR,
        MIN_EFFECTIVE_EDGE_MULTIPLIER,
    };
    use rustc_hash::{FxHashMap, FxHashSet};
    use std::collections::HashMap;

    #[test]
    fn test_haversine_boulder_to_broomfield() {
        let d = haversine_distance(40.0085, -105.2435, 39.927, -105.080);
        // ~16.6 km straight-line
        assert!(d > 16_000.0 && d < 17_200.0, "got {}", d);
    }

    #[test]
    fn test_bearing_and_point_to_segment() {
        let b = get_segment_bearing(40.0, -105.25, 40.01, -105.25);
        assert!(b.abs() < 0.1 || (360.0 - b).abs() < 0.1);
        assert!((bearing_difference_undirected(10.0, 190.0) - 0.0).abs() < 1e-6);
        assert!((bearing_difference_undirected(10.0, 100.0) - 90.0).abs() < 1e-6);

        let d = point_to_segment_distance(40.005, -105.25, 40.0, -105.25, 40.01, -105.25);
        assert!(d < 1e-6);
    }

    #[test]
    fn test_min_effective_multiplier_floor() {
        let mut w = RouteWeights::default();
        w.separated_path = 0.1;
        w.stress_low = 0.5;
        w.offstreet_multiuse = 0.3;
        let (mult, cost) = compute_edge_cost(
            InfraType::SeparatedPath,
            FacilityCode::None,
            StressCode::Low,
            OffstreetCode::MultiUsePath,
            0,
            123,
            100.0,
            0.0,
            BikeRouteCode::None,
            &w,
        );
        assert!((mult - MIN_EFFECTIVE_EDGE_MULTIPLIER).abs() < 1e-9);
        assert!((cost - 100.0 * MIN_EFFECTIVE_EDGE_MULTIPLIER).abs() < 1e-9);
    }

    #[test]
    fn test_divided_arterial_crossing_half_signal_wait() {
        let w = RouteWeights::default();
        let (_, cost_undivided) = compute_edge_cost(
            InfraType::CrossingSafe,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            0,
            -1,
            15.0,
            0.0,
            BikeRouteCode::None,
            &w,
        );
        let (_, cost_divided) = compute_edge_cost(
            InfraType::CrossingSafe,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            FLAG_DIVIDED_ARTERIAL_CROSSING,
            -1,
            15.0,
            0.0,
            BikeRouteCode::None,
            &w,
        );
        assert!((cost_undivided - (15.0 + ARTERIAL_SIGNAL_WAIT_METERS)).abs() < 1e-9);
        assert!((cost_divided - (15.0 + ARTERIAL_SIGNAL_WAIT_METERS * 0.5)).abs() < 1e-9);
    }

    #[test]
    fn test_way_classification_and_contraflow() {
        let w = RouteWeights::default();
        let safe: FxHashSet<i64> = FxHashSet::default();
        let mut busy: FxHashMap<i64, u8> = FxHashMap::default();
        busy.insert(1, HW_BUSY_BIT);

        let mut tags = HashMap::new();
        tags.insert("highway".to_string(), "footway".to_string());
        tags.insert("footway".to_string(), "crossing".to_string());
        let (infra, _) = get_way_class_and_multiplier(&tags, &w, &[1, 2], &safe, &busy);
        assert_eq!(infra, InfraType::CrossingUnsafe);

        let mut oneway_tags = HashMap::new();
        oneway_tags.insert("highway".to_string(), "primary".to_string());
        oneway_tags.insert("lanes".to_string(), "2".to_string());
        oneway_tags.insert("oneway".to_string(), "yes".to_string());
        assert!(compute_is_major_from_tags(&oneway_tags));
        assert_eq!(
            bike_edge_direction(&oneway_tags, "None"),
            TravelDirection::Forward
        );
        assert_eq!(
            bike_edge_direction(&oneway_tags, "Contra Flow Bike Lane"),
            TravelDirection::Both
        );
    }

    #[test]
    fn test_major_road_facility_cap() {
        let w = RouteWeights::default();
        let (mult, _) = compute_edge_cost(
            InfraType::BusyUndesignated,
            FacilityCode::OnStreetBikeLane,
            StressCode::None,
            OffstreetCode::None,
            FLAG_IS_MAJOR,
            42,
            100.0,
            0.0,
            BikeRouteCode::None,
            &w,
        );
        // base capped to busy_with_lane (5.0), * facility_onstreet_lane (0.55) = 2.75
        assert!((mult - 2.75).abs() < 1e-9, "got {}", mult);
    }

    #[test]
    fn test_hill_penalty_and_signed_route_bonus() {
        let w = RouteWeights::default();
        let (flat_mult, _) = compute_edge_cost(
            InfraType::Residential,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            0,
            10,
            100.0,
            0.0,
            BikeRouteCode::None,
            &w,
        );
        let (steep_mult, _) = compute_edge_cost(
            InfraType::Residential,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            0,
            10,
            100.0,
            8.0,
            BikeRouteCode::None,
            &w,
        );
        let (downhill_mult, _) = compute_edge_cost(
            InfraType::Residential,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            0,
            10,
            100.0,
            -8.0,
            BikeRouteCode::None,
            &w,
        );
        let (signed_mult, _) = compute_edge_cost(
            InfraType::Residential,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            0,
            10,
            100.0,
            0.0,
            BikeRouteCode::Rcn,
            &w,
        );
        assert!((flat_mult - downhill_mult).abs() < 1e-9);
        assert!(steep_mult > flat_mult * 1.5, "steep={} flat={}", steep_mult, flat_mult);
        assert!((signed_mult - flat_mult * w.signed_bike_route).abs() < 1e-9);
    }
}
