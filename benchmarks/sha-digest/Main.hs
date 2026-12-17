{-# LANGUAGE BangPatterns #-}

module Main where

import qualified Crypto.Hash.SHA256.Pure as SHA256
import qualified Crypto.Hash.SHA512.Pure as SHA512
import qualified Data.ByteString as Strict
import Data.Bits (shiftR, (.&.))
import Data.Word (Word8, Word64)
import Numeric (showHex)
import System.Environment (getArgs)
import System.Exit (die)

-- | A small, seedable linear congruential generator. Deterministic across
-- runs and platforms so the benchmark never depends on external data or
-- network access.
nextSeed :: Word64 -> Word64
nextSeed seed = seed * 6364136223846793005 + 1442695040888963407

-- | One 4 KiB block of PRNG bytes, the message of every round. It is built
-- once with 'Strict.unfoldrN' rather than through a list, so producing it is
-- a negligible fraction of the run.
chunk :: Strict.ByteString
chunk = fst (Strict.unfoldrN 4096 step 42)
  where
    step :: Word64 -> Maybe (Word8, Word64)
    step seed = Just (fromIntegral ((seed `shiftR` 33) .&. 0xff), nextSeed seed)

-- | Four hash chains. Each round hashes the chunk followed by the previous
-- SHA-256 and SHA-512 digests, and keys each HMAC of the chunk with the
-- previous MAC. Every round depends on the one before, so no round can be
-- shared or skipped.
data Chains = Chains !Strict.ByteString !Strict.ByteString !Strict.ByteString !Strict.ByteString

start :: Chains
start = Chains Strict.empty Strict.empty (Strict.take 32 chunk) (Strict.take 64 chunk)

-- | The pure Haskell implementations of @ppad-sha256@ and @ppad-sha512@.
-- Their default modules hand blocks to C routines using the CPU's SHA
-- instructions when it has them; the @Pure@ modules never do.
round' :: Chains -> Chains
round' (Chains sha256 sha512 mac256 mac512) =
  Chains
    (SHA256.hash (chunk <> sha256))
    (SHA512.hash (chunk <> sha512))
    (SHA256.hmac mac256 chunk)
    (SHA512.hmac mac512 chunk)

digests :: Int -> [String]
digests = go start
  where
    go (Chains a b c d) 0 = map hex [a, b, c, d]
    go !chains n = go (round' chains) (n - 1)

hex :: Strict.ByteString -> String
hex = concatMap byte . Strict.unpack
  where
    byte w = (if w < 16 then ('0' :) else id) (showHex w "")

-- | Rounds per backend and profile. The runner passes the profile and the
-- backend, and each pair of them runs a different number of rounds. The
-- counts are what take an AIHC build about half a second of CPU on an Apple
-- M4 Pro, measured on 2026-12-17 with AIHC 2765d7eb4 plus
-- ai-haskell-compiler/aihc#4308 (merged as 6e24922bc), which first compiled
-- @ppad@ at every level.
-- @--print@ prints the digests of a new count; take the expected ones from
-- @scripts/sha-digest-fixtures.py@, not from this program.
work :: String -> String -> Maybe (Int, [String])
work backend profile
  | backend == "native" = lookup profile [("O0", 109), ("Os", 1018), ("O1", 1917), ("O2", 10500)] >>= withDigests
  | backend == "llvm" = lookup profile [("O0", 35), ("Os", 958), ("O1", 2104), ("O2", 14511)] >>= withDigests
  | backend == "wasm" = lookup profile [("O0", 31), ("Os", 169), ("O1", 626), ("O2", 13228)] >>= withDigests
  | otherwise = Nothing
  where
    withDigests count = (,) count <$> lookup count expectedDigests

-- | The SHA-256, SHA-512, HMAC-SHA-256 and HMAC-SHA-512 chains a correct
-- build ends with for each round count 'work' uses, from Python's hashlib. A
-- miscompiled library fails the run rather than producing a number.
expectedDigests :: [(Int, [String])]
expectedDigests =
  [ ( 31,
      [
        "e7c38016d798763466c1df492074e68b8170f41f1932720c053bdab03bd68ae6",
        "769d7854cd5d093d18894d97147b10c9ca5ec0eae9e8c64f9637cda7a827bb3c6e8bfcc293b7b987fb5ae9b365aee48305e69d7dfefb2ba2396d38c0d3b1a6b1",
        "5208e8ec178bf17d4ba497e9c8cbf7453c9509872435dd7544060c5325e1a036",
        "419c5b10073d5b2d1f8cae93e64f3bf94cae28f0d44568e81936a336b551cf53d7b87059c4d970035cdad0f55787cc7ba94d56da502c9bc55cab95569e672597"
      ]
    ),
    ( 35,
      [
        "7922054cae488971d5ff483469d0f15c45593b5b3c6d7208826ed7b38e718536",
        "09ab23c2bb5c77cb2e467a5cd2c57323edd3e820c520ed43affd6b38fc330f9db98e791ecaad0b960ee4564b87eca03170f13c9b11c5c5ec7d58a5e0ae4a5db6",
        "82c5770832d5725eda95c1b7290f695ce40f4dad7db911c135d23305abe9c0bf",
        "ee59ee219afc23b008caae30bafcae74b81c728a8af8f059c0f493f47ef89aa73e382518a245766474b73222448b663733882185e0c417406dcc68f0e9649005"
      ]
    ),
    ( 109,
      [
        "53997e5052b273e84b8a33d3eb97209d81b31b81da7d3a577947804022e0eaa1",
        "9d615ff6f42dd0af73bc0d4c0d01372ae260926ca3a93e43f9c4c8dbd28f2eb0ddea774c1c96f41560554bea401b7c1462f4dc5d6ec1b7175dfe91b14f42d830",
        "874e0e1250856c99ae12cad0043f11f7f6aebc1e8a07e99814f3b0e2056b16db",
        "9d53e81fa8c279e03fbc6e550ef3e04592549203ba3f0d408416915cc97df4b603b38054cc7f8d66551924e6941162c7d126dfe3feb5a0d19d19074c693e624e"
      ]
    ),
    ( 169,
      [
        "19465d1ced81e34e253c5f243917cd071ee5f083f1af849e831f5a954e2afe07",
        "8466808848ef71367df741749ea2d16f383cfc6fbca65a0c85a02441a86c87f6295f674d1393eba4a1a1d78379645e9a7ed3917079ae2282f5de2ba3cc004763",
        "5d1eeeca064cf80b3e3dac90b9679987f4429d469c6d3e0fb6fcbe97d3fcdfa8",
        "a0d9024a6c8b7c0478217abe1b0f3e2d4cd14100e98865ebd2d6b1697cf28c6c8c63a52c4cdb54ffc6261a5643c65ca1ef3653fd1f92eee8ed5245d65320c274"
      ]
    ),
    ( 626,
      [
        "db6a68b545f3a049c0be7da90ef96c540bbadfa44aeebaae2723ae57b3712d7c",
        "e88a62e4d12881112220c6287ebd130888e43605ab35611d848b71d34a2775af005cad52b783311e4b0c9fb7b71c12692ec37a6c3d65e5aaccdf6e7716cbff87",
        "35e2ae5e934fe9210848eb198ce3d59ad3d09b5f36c5a2bd878da122bc6ee6b0",
        "d2f53f3fa1c2d44d32102b362eaffa028a8e891af592025fe062d54ccb4943d0a581e70a997bb0984daaade686b6a2e1b1ca82eddc855eb55d2b04718ad87f04"
      ]
    ),
    ( 958,
      [
        "9c841d320730c3c6d24f192b114c32f0010711f2c0ec6463a20c045154b12eb9",
        "9de2423fb6cd9e7b94af1d00af6bd97af5834b6dcea6b3fa9bcc2114cf93eff3952c32878d494962f34f86a688bc0bc20bcac8776a1ec6055ad21c731eeddc34",
        "429e34a1c251c7bbb3950d0b67d257b70344a9558c7626c88f3011c343d03add",
        "910b032b6380e340dd584f1b17212aec1c37ca54c66ef5a63a5da6fa8d82b69049028ed736beb0ec8116a24a492af574c0d046d9c8a58684756a32e51a29dc4e"
      ]
    ),
    ( 1018,
      [
        "a46c7471ba6469577a309b8da5dd60e34a02fd21f631cac695b581d3e6a9fb4a",
        "7eb8a92f23c771a74d7e09c9df601ac6e44a430a78fe77cfee2569e446b7b4d54bfff49bc6340f6ba83415cacd79d147ae8aec0995e679c6e14f977f29f03093",
        "3b2836c6b52b0e63ba19f3bcf3c460c6b3bbba3bce884b7175bde086c3afc875",
        "075edd48469eb1bf07229fb09fcb7b3144538f131ffa17d796f4c4034d790816d0f0a89958fd86bee00e58939f3ccefc915aca47416db7cb6002b752b50404eb"
      ]
    ),
    ( 1917,
      [
        "11be751418e74da4d3c49893802911700f525a265e41be461b527b0add1c5e8d",
        "407bd969b0c823a3b9a7f9bd084eade992df1d286d2266c571b2114a2a4286b67502dbf20ebfef403876d8eea1aa6f0514bcab94d0bc84fc31bd534bfa4bc9cd",
        "105eed7b6c4ed654b03428ba35eab4b0a173a2266b3dbfb5ba397a0a4f3f92b2",
        "117132b4e105271afca987e49a74581364814001f1f1191351bdefbe5d7e791d0c33c6501e274f39850a8e6d09283067e684b3e0ad48d6dfd2cf32cc3b7edbf2"
      ]
    ),
    ( 2104,
      [
        "3c42bc647f31c28b1b078725537dc68abd6152cbd16c07a00b25af897aeebbf7",
        "baf3d3e080a4f7bd4a7e3e1c1802f6a188584df1e83b8ceb45001440732b4abbe6b5dcfa17c72a3b829c1c453cab2029ee8b4e4b23ae64d99539553c7f9a8b58",
        "bd64bc7f0a866b349cf1038ed2ef51e26bba5c75b25332ac0442b7af77975fa4",
        "6f3b3150362e3575ea81e41e3d076e86e91f3fed99ea2db8a1462174566883010e7f5af520ba9cc5bdab71d4e159f8cc54c320583d4689b913677b63e9368426"
      ]
    ),
    ( 10500,
      [
        "b5152812bb1024ee0b3eff9f4b362d2431b67845874a7c5a7f3627f90f46caa5",
        "058d9caca70b3f3d0287c144614d54e171dea44f9e057726f123c9e2387a88da7b4e98d28af8491fc3f9eed1f94a61cc74b04e6aa928f918a5caf353971a7f94",
        "721ce14b2080e1d5727fa07fa88f07f8f7b4765c4682af24b40c5ba85dc00d47",
        "25e6867d3b2aa12f443a4a66f08c05c9ccd15c3ec5d855814c3af2598becf9bdaecaed9e611996f3de3b99aabd84c3b368f6882203cbf4d29e89e2ed8cfbffa6"
      ]
    ),
    ( 13228,
      [
        "a3104af2d0d97050281fe48e38dc155e499eab4870bc06c6c11c565db0146568",
        "8d243b66df08980a387d2c1e9f9557528fad50db88d4809cbb53fa67b21f073bff455abf2f114cad239decd41ea9afaa91c94965d2df116b1b8993a885e72b8f",
        "b9b4c138a3603fb402ac34e1259731999d15f5d0c678ab0dde6962aa76d5a076",
        "784ab702566b2b194065957a15c26624a90a39ec611a4dc21739dfbf4b5831ffd573afb41221cc7c442d3fd0082337dfa7fae14ac1d2bf16bff5c381b6421f81"
      ]
    ),
    ( 14511,
      [
        "0d7326acd7a2bb7b595409d9ed7ab4a28420d3b948a0b676716c035c632d85bd",
        "0dd3c8f64f8fc72aaaf435bc7b33ac13540cf4885e5bc4f9e9a716e8749d71bd05096b03f4332e267d77c9391798ad7f53a8b22a028ba34bc65a33e45ecba6c1",
        "182ad9d9d462444be592af4511cc81bba97992367f4987738aba4548d73fab7b",
        "407b920b89038d4ae07c535a0c234be620fbe942da99a629b2163ada4ef8bebe13a8dc7c3db92ef47fb1af8fd5f3bb6073c13ddc7cb6bb9a75c3765b54a85054"
      ]
    )
  ]

main :: IO ()
main = do
  args <- getArgs
  case args of
    [profile, backend] | Just (rounds, expected) <- work backend profile ->
      putStrLn (if digests rounds == expected then "ok" else "fail")
    ["--print", rounds] -> do
      mapM_ putStrLn (digests (read rounds))
      die "printed"
    _ -> die "usage: sha-digest <O0|Os|O1|O2> <native|llvm|wasm> | --print <rounds>"
