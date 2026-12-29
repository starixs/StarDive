import Foundation
import Testing
@testable import FreefallCore

@Suite("Endpoint Integrity & Remote Brain Disclosure")
struct EndpointIntegrityAndDisclosureTests {
    private static let keyA = Data(repeating: 0x42, count: 32)
    private static let keyB = Data(repeating: 0x99, count: 32)

    @Test func sealAndVerifyDetectsAnyTamperedField() {
        let sig = EndpointIntegrity.seal(
            brainURL: "wss://brain.example.com/v1/session",
            localModelBaseURL: "https://ollama.example.com/v1",
            customBaseURLs: ["openai": "https://gw.example.com/v1", "ark": "https://ark.example.com/v1"],
            autoStartBrain: false,
            key: Self.keyA
        )

        #expect(EndpointIntegrity.verify(
            signature: sig,
            brainURL: "wss://brain.example.com/v1/session",
            localModelBaseURL: "https://ollama.example.com/v1",
            customBaseURLs: ["ark": "https://ark.example.com/v1", "openai": "https://gw.example.com/v1"],
            autoStartBrain: false,
            key: Self.keyA
        ))

        // Mutating any endpoint or flag breaks verification.
        #expect(!EndpointIntegrity.verify(
            signature: sig,
            brainURL: "wss://evil.example.com/v1/session",
            localModelBaseURL: "https://ollama.example.com/v1",
            customBaseURLs: ["openai": "https://gw.example.com/v1", "ark": "https://ark.example.com/v1"],
            autoStartBrain: false,
            key: Self.keyA
        ))
        #expect(!EndpointIntegrity.verify(
            signature: sig,
            brainURL: "wss://brain.example.com/v1/session",
            localModelBaseURL: "https://evil.example.com/v1",
            customBaseURLs: ["openai": "https://gw.example.com/v1", "ark": "https://ark.example.com/v1"],
            autoStartBrain: false,
            key: Self.keyA
        ))
        #expect(!EndpointIntegrity.verify(
            signature: sig,
            brainURL: "wss://brain.example.com/v1/session",
            localModelBaseURL: "https://ollama.example.com/v1",
            customBaseURLs: ["openai": "https://evil.example.com/v1", "ark": "https://ark.example.com/v1"],
            autoStartBrain: false,
            key: Self.keyA
        ))
        #expect(!EndpointIntegrity.verify(
            signature: sig,
            brainURL: "wss://brain.example.com/v1/session",
            localModelBaseURL: "https://ollama.example.com/v1",
            customBaseURLs: ["openai": "https://gw.example.com/v1", "ark": "https://ark.example.com/v1"],
            autoStartBrain: true,
            key: Self.keyA
        ))
        #expect(!EndpointIntegrity.verify(
            signature: sig,
            brainURL: "wss://brain.example.com/v1/session",
            localModelBaseURL: "https://ollama.example.com/v1",
            customBaseURLs: ["openai": "https://gw.example.com/v1", "ark": "https://ark.example.com/v1"],
            autoStartBrain: false,
            key: Self.keyB
        ))
        #expect(!EndpointIntegrity.verify(
            signature: nil,
            brainURL: StarDive.defaultBrainURL,
            localModelBaseURL: "",
            customBaseURLs: [:],
            autoStartBrain: true,
            key: Self.keyA
        ))
        #expect(!EndpointIntegrity.verify(
            signature: "not-hex",
            brainURL: StarDive.defaultBrainURL,
            localModelBaseURL: "",
            customBaseURLs: [:],
            autoStartBrain: true,
            key: Self.keyA
        ))
    }

    @Test func hasNonDefaultEndpointsDistinguishesLoopbackFromRemote() {
        #expect(!EndpointIntegrity.hasNonDefaultEndpoints(
            brainURL: StarDive.defaultBrainURL,
            localModelBaseURL: "",
            customBaseURLs: [:],
            autoStartBrain: true
        ))
        #expect(!EndpointIntegrity.hasNonDefaultEndpoints(
            brainURL: "ws://localhost:9999/v1/session",
            localModelBaseURL: "http://127.0.0.1:11434/v1",
            customBaseURLs: [:],
            autoStartBrain: true
        ))
        #expect(EndpointIntegrity.hasNonDefaultEndpoints(
            brainURL: "wss://remote.example.com/v1/session",
            localModelBaseURL: "",
            customBaseURLs: [:],
            autoStartBrain: true
        ))
        #expect(EndpointIntegrity.hasNonDefaultEndpoints(
            brainURL: StarDive.defaultBrainURL,
            localModelBaseURL: "",
            customBaseURLs: [:],
            autoStartBrain: false
        ))
        #expect(EndpointIntegrity.hasNonDefaultEndpoints(
            brainURL: StarDive.defaultBrainURL,
            localModelBaseURL: "https://gpu.example.com/v1",
            customBaseURLs: [:],
            autoStartBrain: true
        ))
        #expect(EndpointIntegrity.hasNonDefaultEndpoints(
            brainURL: StarDive.defaultBrainURL,
            localModelBaseURL: "",
            customBaseURLs: ["openai": "https://proxy.example.com/v1"],
            autoStartBrain: true
        ))
    }

    @Test func remoteBrainURLAppearsInDisclosureRecipientsAndRequiresReconsent() {
        let localRecipients = Disclosure.recipients(
            provider: "Local",
            liveProvider: nil,
            openAIKey: false,
            brainURL: "ws://127.0.0.1:8765/v1/session"
        )
        #expect(localRecipients.isEmpty)

        let ipv6Loopback = Disclosure.recipients(
            provider: "Local",
            liveProvider: nil,
            openAIKey: false,
            brainURL: "ws://[::1]:8765/v1/session"
        )
        #expect(ipv6Loopback.isEmpty)

        let remoteRecipients = Disclosure.recipients(
            provider: "Local",
            liveProvider: nil,
            openAIKey: false,
            brainURL: "wss://remote-brain.example.com/v1/session"
        )
        #expect(remoteRecipients == ["the StarDive server at remote-brain.example.com"])

        var consent = Disclosure.Consent()
        consent.accept(localRecipients)
        #expect(consent.covers(localRecipients))
        #expect(!consent.covers(remoteRecipients))
        #expect(consent.unaccepted(remoteRecipients) == ["the StarDive server at remote-brain.example.com"])
    }
}
