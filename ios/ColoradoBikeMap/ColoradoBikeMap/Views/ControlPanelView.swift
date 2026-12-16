import SwiftUI
import CoreLocation

struct ControlPanelView: View {
    @Binding var isCollapsed: Bool
    @Binding var selectedPresetId: String?
    @Binding var selectedPlayground: Playground?
    
    // Dynamic config passed down from MapViewModel
    let presets: [PresetConfig]
    let weightsMetadata: [WeightConfig]
    let playgrounds: [Playground]
    
    @Binding var weights: [String: Double]
    let isWeightsLocked: Bool
    let onResetWeights: () -> Void
    @Binding var showOfficialRoutes: Bool
    
    // Route metrics & triggers
    let routeDistance: Double? // in miles
    let routeCost: Double?
    var elevationSummary: ElevationSummary? = nil
    var elevationProfile: [ElevationProfilePoint]? = nil
    let maneuvers: [Maneuver]
    let onStartNavigation: () -> Void
    let onSelectPreset: (PresetConfig) -> Void
    
    // Accordion expand states
    @State private var expandPresets = true
    @State private var expandWeights = false
    @State private var expandLayers = false
    @State private var expandHelp = false

    var body: some View {
        VStack(spacing: 0) {
            // Drag grab bar + Header
            grabBarSection

            if !isCollapsed {
                ScrollView {
                    VStack(spacing: 16) {
                        // Section 1: Presets & Wayfinding
                        presetsDisclosure

                        Divider().background(Color.white.opacity(0.1))

                        // Section 2: Routing Weights
                        weightsDisclosure

                        Divider().background(Color.white.opacity(0.1))

                        // Section 3: Map Layers
                        layersDisclosure

                        Divider().background(Color.white.opacity(0.1))

                        // Section 4: Instruction
                        helpDisclosure

                        // Active route summary card
                        if routeDistance != nil {
                            routeSummaryCard
                        }
                    }
                    .padding(.horizontal, 16)
                    .padding(.bottom, 32)
                }
            }
        }
        .frame(maxWidth: .infinity)
        .background(
            Color(white: 0.1)
                .opacity(0.85)
                .background(.ultraThinMaterial)
        )
        .cornerRadius(16, corners: [.topLeft, .topRight])
        .shadow(color: Color.black.opacity(0.3), radius: 10, x: 0, y: -5)
    }

    // MARK: - Subviews

    private var grabBarSection: some View {
        VStack(spacing: 8) {
            Capsule()
                .fill(Color.secondary.opacity(0.5))
                .frame(width: 40, height: 4)
                .padding(.top, 8)
                .onTapGesture {
                    withAnimation(.spring()) {
                        isCollapsed.toggle()
                    }
                }
            
            HStack {
                HStack(spacing: 8) {
                    Image(systemName: "bicycle")
                        .foregroundColor(.emeraldGreen)
                        .font(.title2)
                    Text("Colorado Bike Map")
                        .font(.headline)
                        .fontWeight(.bold)
                        .foregroundColor(.white)
                }
                Spacer()
                
                Button(action: {
                    withAnimation(.spring()) {
                        isCollapsed.toggle()
                    }
                }) {
                    Image(systemName: isCollapsed ? "chevron.up.circle.fill" : "chevron.down.circle.fill")
                        .foregroundColor(.secondary)
                        .font(.title3)
                }
            }
            .padding(.horizontal, 16)
            .padding(.bottom, 8)
        }
    }

    private var presetsDisclosure: some View {
        DisclosureGroup(isExpanded: $expandPresets) {
            VStack(alignment: .leading, spacing: 12) {
                // Preset List
                ForEach(presets) { preset in
                    Button(action: {
                        selectedPresetId = preset.name
                        onSelectPreset(preset)
                    }) {
                        HStack {
                            VStack(alignment: .leading, spacing: 2) {
                                Text(preset.name)
                                    .font(.subheadline)
                                    .fontWeight(.semibold)
                                    .foregroundColor(selectedPresetId == preset.name ? .emeraldGreen : .white)
                                Text(preset.desc)
                                    .font(.caption2)
                                    .foregroundColor(.secondary)
                            }
                            Spacer()
                            if selectedPresetId == preset.name {
                                Image(systemName: "checkmark.circle.fill")
                                    .foregroundColor(.emeraldGreen)
                            }
                        }
                        .padding(.vertical, 8)
                        .padding(.horizontal, 10)
                        .background(
                            RoundedRectangle(cornerRadius: 8)
                                .fill(selectedPresetId == preset.name ? Color.emeraldGreen.opacity(0.1) : Color.white.opacity(0.05))
                        )
                    }
                }

            }
            .padding(.top, 6)
        } label: {
            HStack(spacing: 8) {
                Image(systemName: "map")
                    .foregroundColor(.emeraldGreen)
                Text("Presets & Destinations")
                    .font(.subheadline)
                    .fontWeight(.bold)
                    .foregroundColor(.white)
            }
        }
    }

    private var weightsDisclosure: some View {
        DisclosureGroup(isExpanded: $expandWeights) {
            WeightSlidersView(
                weights: $weights,
                metadata: weightsMetadata,
                isLocked: isWeightsLocked,
                onReset: onResetWeights
            )
            .padding(.top, 6)
        } label: {
            HStack(spacing: 8) {
                Image(systemName: "slider.horizontal.3")
                    .foregroundColor(.emeraldGreen)
                Text("Routing Weights")
                    .font(.subheadline)
                    .fontWeight(.bold)
                    .foregroundColor(.white)
            }
        }
    }

    private var layersDisclosure: some View {
        DisclosureGroup(isExpanded: $expandLayers) {
            VStack(alignment: .leading, spacing: 10) {
                Toggle(isOn: $showOfficialRoutes) {
                    HStack(spacing: 8) {
                        Image(systemName: "map.fill")
                            .foregroundColor(.emeraldGreen)
                        VStack(alignment: .leading, spacing: 2) {
                            Text("Official Bike Routes")
                                .font(.subheadline)
                                .foregroundColor(.white)
                            Text("Overlay official bike paths")
                                .font(.caption2)
                                .foregroundColor(.secondary)
                        }
                    }
                }
                .tint(.emeraldGreen)
            }
            .padding(.top, 6)
        } label: {
            HStack(spacing: 8) {
                Image(systemName: "layers.fill")
                    .foregroundColor(.emeraldGreen)
                Text("Map Layers")
                    .font(.subheadline)
                    .fontWeight(.bold)
                    .foregroundColor(.white)
            }
        }
    }

    private var helpDisclosure: some View {
        DisclosureGroup(isExpanded: $expandHelp) {
            VStack(alignment: .leading, spacing: 8) {
                Text("• Long-press on the map to drop a Start pin.")
                Text("• Double-tap on the map to set a Destination pin.")
                Text("• Adjust sliders to avoid busy streets.")
                Text("• Press 'Navigate' for turn instructions.")
            }
            .font(.caption)
            .foregroundColor(.secondary)
            .padding(.top, 6)
        } label: {
            HStack(spacing: 8) {
                Image(systemName: "questionmark.circle")
                    .foregroundColor(.emeraldGreen)
                Text("How to Use")
                    .font(.subheadline)
                    .fontWeight(.bold)
                    .foregroundColor(.white)
            }
        }
    }

    private var routeSummaryCard: some View {
        VStack(spacing: 12) {
            HStack {
                VStack(alignment: .leading, spacing: 4) {
                    Text("ROUTE SUMMARY")
                        .font(.caption)
                        .fontWeight(.bold)
                        .foregroundColor(.emeraldGreen)
                    
                    HStack(spacing: 12) {
                        VStack(alignment: .leading) {
                            Text("Distance")
                                .font(.caption2)
                                .foregroundColor(.secondary)
                            Text(String(format: "%.1f miles", routeDistance ?? 0))
                                .font(.subheadline)
                                .fontWeight(.bold)
                                .foregroundColor(.white)
                        }
                        
                        VStack(alignment: .leading) {
                            Text("Stress Cost")
                                .font(.caption2)
                                .foregroundColor(.secondary)
                            Text(String(format: "%.1f", routeCost ?? 0))
                                .font(.subheadline)
                                .fontWeight(.bold)
                                .foregroundColor(.white)
                        }
                    }
                }
                Spacer()
                
                Button(action: onStartNavigation) {
                    HStack {
                        Image(systemName: "play.fill")
                        Text("Navigate")
                    }
                    .font(.subheadline)
                    .fontWeight(.bold)
                    .foregroundColor(.white)
                    .padding(.vertical, 10)
                    .padding(.horizontal, 16)
                    .background(Color.emeraldGreen)
                    .cornerRadius(8)
                }
            }
            
            if !maneuvers.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    Text("Turn-by-Turn Preview")
                        .font(.caption)
                        .fontWeight(.bold)
                        .foregroundColor(.secondary)
                    
                    ScrollView {
                        VStack(alignment: .leading, spacing: 8) {
                            ForEach(0..<min(3, maneuvers.count), id: \.self) { idx in
                                HStack(spacing: 8) {
                                    Image(systemName: maneuvers[idx].iconName)
                                        .foregroundColor(.emeraldGreen)
                                        .font(.caption)
                                    Text(maneuvers[idx].shortInstruction)
                                        .font(.caption)
                                        .foregroundColor(.white)
                                }
                            }
                            if maneuvers.count > 3 {
                                Text("+ \(maneuvers.count - 3) more maneuvers")
                                    .font(.caption2)
                                    .foregroundColor(.secondary)
                            }
                        }
                    }
                    .frame(maxHeight: 60)
                }
                .padding(.top, 4)
            }

            if let summary = elevationSummary {
                ElevationProfileChartView(
                    summary: summary,
                    profile: elevationProfile ?? []
                )
            }
        }
        .padding(12)
        .background(Color.white.opacity(0.06))
        .cornerRadius(12)
        .overlay(
            RoundedRectangle(cornerRadius: 12)
                .stroke(Color.white.opacity(0.1), lineWidth: 1)
        )
    }
}

// RoundedCorner extension to style corners in SwiftUI
extension View {
    func cornerRadius(_ radius: CGFloat, corners: UIRectCorner) -> some View {
        clipShape(RoundedCorner(radius: radius, corners: corners))
    }
}

struct RoundedCorner: Shape {
    var radius: CGFloat = .infinity
    var corners: UIRectCorner = .allCorners

    func path(in rect: CGRect) -> Path {
        let path = UIBezierPath(roundedRect: rect, byRoundingCorners: corners, cornerRadii: CGSize(width: radius, height: radius))
        return Path(path.cgPath)
    }
}

/// Compact, responsive elevation summary & grade-colored profile chart for route cards.
struct ElevationProfileChartView: View {
    let summary: ElevationSummary
    let profile: [ElevationProfilePoint]

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                HStack(spacing: 5) {
                    Image(systemName: "mountain.2.fill")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundColor(.emeraldGreen)
                    Text("↑ \(summary.totalAscentFeet) ft")
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundColor(.onSurface)
                    Text("↓ \(summary.totalDescentFeet) ft")
                        .font(.system(size: 12, weight: .medium))
                        .foregroundColor(.onSurfaceVariant)
                }

                Spacer()

                Text(String(format: "Max %.1f%%", summary.maxGradePct))
                    .font(.system(size: 11, weight: .bold))
                    .foregroundColor(.amberGold)
                    .padding(.horizontal, 7)
                    .padding(.vertical, 2)
                    .background(Color.amberGold.opacity(0.14))
                    .clipShape(Capsule())
            }

            if profile.count >= 2 {
                VStack(spacing: 2) {
                    Canvas { context, size in
                        let totalDist = max(1.0, profile.last?.distanceMeters ?? 1.0)
                        let elevs = profile.map(\.elevationMeters)
                        let minE = elevs.min() ?? 0.0
                        let maxE = elevs.max() ?? 1.0
                        let span = max(15.0, maxE - minE)
                        let minPlot = minE - span * 0.08
                        let plotSpan = max(1.0, (maxE + span * 0.08) - minPlot)

                        let padX: CGFloat = 2
                        let padTop: CGFloat = 4
                        let padBottom: CGFloat = 4
                        let plotW = max(1, size.width - padX * 2)
                        let plotH = max(1, size.height - padTop - padBottom)

                        let points: [CGPoint] = profile.map { pt in
                            let x = padX + CGFloat(pt.distanceMeters / totalDist) * plotW
                            let normY = (pt.elevationMeters - minPlot) / plotSpan
                            let y = padTop + CGFloat(1.0 - normY) * plotH
                            return CGPoint(x: x, y: y)
                        }

                        var fillPath = Path()
                        if let first = points.first, let last = points.last {
                            fillPath.move(to: CGPoint(x: first.x, y: padTop + plotH))
                            for p in points {
                                fillPath.addLine(to: p)
                            }
                            fillPath.addLine(to: CGPoint(x: last.x, y: padTop + plotH))
                            fillPath.closeSubpath()
                            context.fill(
                                fillPath,
                                with: .linearGradient(
                                    Gradient(colors: [Color.cyanTeal.opacity(0.28), Color.cyanTeal.opacity(0.03)]),
                                    startPoint: CGPoint(x: 0, y: padTop),
                                    endPoint: CGPoint(x: 0, y: padTop + plotH)
                                )
                            )
                        }

                        for i in 1..<points.count {
                            var segPath = Path()
                            segPath.move(to: points[i - 1])
                            segPath.addLine(to: points[i])
                            let g = profile[i].gradePct
                            let color: Color = g > 6.0 ? .crimsonRed : (g > 3.0 ? .amberGold : .emeraldGreen)
                            context.stroke(segPath, with: .color(color), style: StrokeStyle(lineWidth: 2.0, lineCap: .round))
                        }
                    }
                    .frame(height: 54)

                    HStack {
                        Text("\(summary.minElevationFeet) – \(summary.maxElevationFeet) ft")
                            .font(.system(size: 10))
                            .foregroundColor(.onSurfaceVariant)
                        Spacer()
                        if let totalMi = profile.last?.distanceMiles {
                            Text(String(format: "%.1f mi", totalMi))
                                .font(.system(size: 10))
                                .foregroundColor(.onSurfaceVariant)
                        }
                    }
                }
            }
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 8)
        .background(Color.white.opacity(0.04))
        .cornerRadius(10)
        .overlay(
            RoundedRectangle(cornerRadius: 10)
                .stroke(Color.white.opacity(0.08), lineWidth: 1)
        )
    }
}
