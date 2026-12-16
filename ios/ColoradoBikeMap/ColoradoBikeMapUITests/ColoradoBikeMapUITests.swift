//
//  ColoradoBikeMapUITests.swift
//  ColoradoBikeMapUITests
//
//  Created by MBP on 6/5/26.
//

import XCTest

final class ColoradoBikeMapUITests: XCTestCase {

    override func setUpWithError() throws {
        // Put setup code here. This method is called before the invocation of each test method in the class.

        // In UI tests it is usually best to stop immediately when a failure occurs.
        continueAfterFailure = false

        // In UI tests it’s important to set the initial state - such as interface orientation - required for your tests before they run. The setUp method is a good place to do this.
    }

    override func tearDownWithError() throws {
        // Put teardown code here. This method is called after the invocation of each test method in the class.
    }

    @MainActor
    func testExample() throws {
        // UI tests must launch the application that they test.
        let app = XCUIApplication()
        app.launch()

        // Use XCTAssert and related functions to verify your tests produce the correct results.
        // XCUIAutomation Documentation
        // https://developer.apple.com/documentation/xcuiautomation
    }

    @MainActor
    func testRoutingRegionMenuHandlesMediumLongName() throws {
        let app = XCUIApplication()
        app.launch()

        let settingsTab = app.buttons["Settings"]
        XCTAssertTrue(settingsTab.waitForExistence(timeout: 10))
        settingsTab.tap()

        let regionButton = app.buttons["Region"]
        XCTAssertTrue(regionButton.waitForExistence(timeout: 10))
        regionButton.tap()

        let longRegionOption = app.buttons["Louisville & Lafayette"]
        XCTAssertTrue(longRegionOption.waitForExistence(timeout: 5))
        longRegionOption.tap()

        XCTAssertEqual(regionButton.value as? String, "Louisville & Lafayette")
        XCTAssertLessThanOrEqual(regionButton.frame.height, 60)

        let attachment = XCTAttachment(screenshot: app.screenshot())
        attachment.name = "SettingsRoutingRegionLongName"
        attachment.lifetime = .keepAlways
        add(attachment)
    }

    @MainActor
    func testPlaygroundListFiltersBySelectedRegion() throws {
        let app = XCUIApplication()
        app.launch()

        let useLocationButton = app.buttons["Use My Current Location"]
        if useLocationButton.waitForExistence(timeout: 3) {
            useLocationButton.tap()
            let springboard = XCUIApplication(bundleIdentifier: "com.apple.springboard")
            let allowWhileUsing = springboard.buttons["Allow While Using App"]
            let allowOnce = springboard.buttons["Allow Once"]
            if allowWhileUsing.waitForExistence(timeout: 3) {
                allowWhileUsing.tap()
            } else if allowOnce.waitForExistence(timeout: 2) {
                allowOnce.tap()
            }
        }

        let openSearchButton = app.buttons["Open route search"]
        XCTAssertTrue(openSearchButton.waitForExistence(timeout: 10))
        openSearchButton.tap()

        let regionMenuButton = app.buttons["Switch map area"]
        XCTAssertTrue(regionMenuButton.waitForExistence(timeout: 10))
        regionMenuButton.tap()

        let llOption = app.buttons["Louisville & Lafayette"]
        XCTAssertTrue(llOption.waitForExistence(timeout: 5))
        llOption.tap()

        let playgroundButton = app.buttons["Choose playground destination"]
        XCTAssertTrue(playgroundButton.waitForExistence(timeout: 5))
        playgroundButton.tap()

        let heritagePark = app.buttons.containing(NSPredicate(format: "label CONTAINS %@", "Heritage Park Playground")).firstMatch
        XCTAssertTrue(heritagePark.waitForExistence(timeout: 10))

        let boulderPark = app.buttons.containing(NSPredicate(format: "label CONTAINS %@", "Arapahoe Ridge Park")).firstMatch
        XCTAssertFalse(boulderPark.exists)

        let broomfieldPark = app.buttons.containing(NSPredicate(format: "label CONTAINS %@", "Broadlands East Park")).firstMatch
        XCTAssertFalse(broomfieldPark.exists)

        let attachment = XCTAttachment(screenshot: app.screenshot())
        attachment.name = "RoutePlannerPlaygroundsFiltered"
        attachment.lifetime = .keepAlways
        add(attachment)
    }

    @MainActor
    func testRoutePlannerDestinationPinIsNotObscuredByThemeButton() throws {
        let app = XCUIApplication()
        app.launch()

        let useLocationButton = app.buttons["Use My Current Location"]
        if useLocationButton.waitForExistence(timeout: 3) {
            useLocationButton.tap()
            let springboard = XCUIApplication(bundleIdentifier: "com.apple.springboard")
            let allowWhileUsing = springboard.buttons["Allow While Using App"]
            let allowOnce = springboard.buttons["Allow Once"]
            if allowWhileUsing.waitForExistence(timeout: 3) {
                allowWhileUsing.tap()
            } else if allowOnce.waitForExistence(timeout: 2) {
                allowOnce.tap()
            }
        }

        let openSearchButton = app.buttons["Open route search"]
        XCTAssertTrue(openSearchButton.waitForExistence(timeout: 10))

        // Theme toggle is visible while browsing the map
        let daylightToggle = app.buttons["Switch to Daylight map"]
        let darkToggle = app.buttons["Switch to Dark map"]
        XCTAssertTrue(daylightToggle.waitForExistence(timeout: 5) || darkToggle.exists)

        // Open Route Planner (which focuses Destination and brings up the keyboard)
        openSearchButton.tap()

        let destinationPinButton = app.buttons["Choose destination on map"]
        XCTAssertTrue(destinationPinButton.waitForExistence(timeout: 5))
        XCTAssertTrue(destinationPinButton.isHittable)

        // Floating theme button must not overlap or remain visible over the Route Planner
        XCTAssertFalse(daylightToggle.exists)
        XCTAssertFalse(darkToggle.exists)

        // Tapping the destination pin button works cleanly and collapses Route Planner to the pin-selection banner
        destinationPinButton.tap()

        let mapPinBanner = app.staticTexts["Tap Map to Set Destination"]
        XCTAssertTrue(mapPinBanner.waitForExistence(timeout: 5))
        XCTAssertTrue(daylightToggle.waitForExistence(timeout: 5) || darkToggle.exists)
    }

    @MainActor
    func testLaunchPerformance() throws {
        // This measures how long it takes to launch your application.
        measure(metrics: [XCTApplicationLaunchMetric()]) {
            XCUIApplication().launch()
        }
    }
}
