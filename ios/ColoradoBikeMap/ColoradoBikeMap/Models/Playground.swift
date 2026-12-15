import Foundation
import CoreLocation

/// Represents a playground location parsed from the backend API.
struct Playground: Codable, Identifiable, Hashable {
    var id: String { name } // Name is unique in the dropdown list
    
    let lat: Double
    let lon: Double
    let name: String
    let region: String?
    let city: String?

    init(lat: Double, lon: Double, name: String, region: String? = nil, city: String? = nil) {
        self.lat = lat
        self.lon = lon
        self.name = name
        self.region = region
        self.city = city
    }

    var coordinate: CLLocationCoordinate2D {
        CLLocationCoordinate2D(latitude: lat, longitude: lon)
    }
}
