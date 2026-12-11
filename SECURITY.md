# cargo-quickinstall security

#### Security and Trust

It's worth digging into the `cargo-quickinstall` trust model at this point. 

The trust model is currently:

1. You trust the author of the crate that you asked for, and its dependencies.
2. You trust me to be acting in good faith, and to have configured GitHub actions and GitHub releases correctly, and my sandboxing to be adequate.
3. You trust GitHub not to replace everyone's released binaries with cryptomalware.

This means that (assuming that you trust `cargo-quickinstall`, and that our sandboxing is solid) by running `cargo quickinstall $CRATE`, you're not forced to trust anyone that you're not already trusting by running `cargo install $CRATE`.

`cargo-quickinstall` does not trust the author of **any** package on crates.io. As soon as we have run the crate's `build.rs` or any proc macros, we must treat the build box as compromised. There is some gymnastics involved in achieving this, so bear with me.

#### GitHub Actions Gymnastics

The [cronjob](https://github.com/alsuren/cargo-quickinstall/blob/main/.github/workflows/cronjob.yml) works out which crate needs to be built next for each target architecture, and which runner OS we need to build it on.

The workflow that does the building is given `$CRATE` `$VERSION` `$BUILD_OS` and `$TARGET_ARCH`. We currently supply these variables by running `sed` over a [template](https://github.com/alsuren/cargo-quickinstall/blob/main/.github/workflows/build-package.yml.template), and committing the result to git. If I was writing it again today from scratch, I might revisit this decision, but this works well enough for now.

We spin up a runner with `$BUILD_OS` and [`permissions: {}`](https://github.com/alsuren/cargo-quickinstall/pull/86) on it, and do the build. This essentially runs `cargo install $crate` and then tars up the resulting binaries and uses `actions/upload-artifact` to upload it with a known filename, so that it is available for other jobs in the same build pipeline. 

**Security notice:** I'm assuming that all runners are able to use `actions/upload-artifact` without any extra creds. ~I've not really dug into it that much.~ If it turns out that the runner is being given some kind of god token, and that token is available to `$CRATE`'s untrusted `build.rs` for doing anything other than uploading build artifacts then we're in big trouble. If you believe this to be the case, please email me so that I can stop building new packages and do a proper audit/redesign.


Once the builder is finished, we throw it in the bin, and spin up a new `ubuntu-20.04` runner. This downloads the tarball from `actions/upload-artifact`[^2] and uploads it to GitHub Releases (previously bintray).

[^2]:
    previously bintray

By doing this whole dance, we ensure that a malicious crate author can only poison the tarball of their own crate, or any crates that depends on their crate. If you run `cargo install $CRATE` then you already trust every crate in `$CRATE`'s dependency tree, and you already trust GitHub for the crates.io index. Assuming that you trust `cargo-quickinstall` and that our sandboxing is solid, by using `cargo install $CRATE`, you're not forced to trust anyone that you're not already trusting by running `cargo install $CRATE`.

![Sequence diagram of GitHub Actions builders](/images/quickinstall/quickinstall-blog-post-ci-sequence-diagram.excalidraw.png)

There are probably massive holes in this logic. Even if it's all sound, `cargo-quickinstall` has never been audited. If you work at Microsoft/GitHub and/or would like to sponsor a security researcher to help me audit this, please leave a comment on [this issue](https://github.com/alsuren/cargo-quickinstall/issues/49) or contact me privately.

> EDIT 2022-07-24: When pair-reviewing this post with [@alecmocatta](https://github.com/alecmocatta), he pointed me to a [github security article](https://securitylab.github.com/research/github-actions-preventing-pwn-requests/) on the matter. It seems sensible to assume that the runner for the "build" is a VM that contains both the untrusted code and an orchestration process that has access to the GITHUB_TOKEN for the whole build.
>
> He also advised me not to trust any isolation boundary that's less strong than full-on VM isolation.
>
> This stalled me for a while. I came up with [an excessively complicated scheme](https://github.com/alsuren/cargo-quickinstall/issues/49), and we agreed that it would probably work, but was very unsatisfying. When I sat down to implement it on the weekend, I stumbled on [a mechanism](https://docs.github.com/en/actions/using-workflows/workflow-syntax-for-github-actions#jobsjob_idpermissions) to neuter the GITHUB_TOKEN that is sent to the runner. The fix ended up being [a single line](https://github.com/alsuren/cargo-quickinstall/pull/86/files).
>
> I have not yet found a way for a malicious crate to extract the secret and use it to do anything. I also don't have any reason to believe that anyone else has done so. I will therefore be keeping all previously built packages published in the repo as-is. If you believe that this is unwise, and would like to help me implement a better security process, please comment on [this issue](https://github.com/alsuren/cargo-quickinstall/issues/49) and I will set up a call to pair on it.

